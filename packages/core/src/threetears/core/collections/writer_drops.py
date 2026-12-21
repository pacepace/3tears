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
  cleared). A load committing in several requests is noted once: its units and drops under its newest token noted,
  its other tokens keeping their scopes and removals (:meth:`WriterDrops.committed`). Applied over the copy's held units in the log's order, each commit as its delta file applies: its removals
  first, then its units, then its drops. So a unit this writer removed is not held (it outranks nothing) until its copy
  applies the removal, and a unit it wrote again in a later commit is held again. Why removals too (the owner's ruling,
  2026-12-03): until the copy applies a removal its held units still show the unit, and a load of an older unit of the
  group was named as let go, leaving the group holding neither. An entry goes once the copy holds its commit, judged per
  scope by the one rule (:mod:`~threetears.core.collections.scope_standing`, as :meth:`WriterDrops.ready` judges): the
  label's position (``WriterCopy.label_at``) at or past the token, never the table's own mark (which waits for the
  whole table: prod 2026-12-20, write 4310 after 4309's abandon), and none of the entry's scopes held back by the
  copy's label for a write in progress (a ``PartialStamp``'s ``held`` less its ``withheld``; a removal
  spanning every scope, the empty prefix, waits for none so held). A scope only withheld does not keep an applied entry
  (2026-12-13, the forecast loader waiting on itself: "A scope a dead write withheld" below). From then the copy's own
  held units are the truth. No clock and no poll: it is pruned at the next call, from the position the caller hands
  in. :meth:`WriterDrops.noted_why` says, from memory, why each noted scope is still noted.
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
state) is named for only once it is **ready**: the copy is caught up on the scope to the **takeover head** (the
table's newest epoch in the change log as it stood at the first :meth:`WriterDrops.ready` with a scope waiting, read
once from NATS through the writer's generation source, never L3, and kept) by the one per-scope rule the copy's label
is said by (:mod:`~threetears.core.collections.scope_standing`: the label's position at or past the head, the scope not
held by the label; never the table's own mark, which waits for the whole table), and the copy's held units are derived
(no whole settle due). Every commit this writer did not make is at or
before that head: the caller lets the object go whenever another writer held the lease in between (judged from its
lease record, "Tied to the writer's own holdings"), so no other writer committed after the head was read. Every later
commit is this writer's own and in its note. So a scope stays ready for this object's life (its own loads holding it
in the label, or a whole settle due, never make it wait again), except while the copy's label says it is only
withheld (below: a later write of this writer's own died there; reports' builder, 2026-12-13), and a scope asked
while the writer keeps loading others is judged against a fixed head, never one its own loads keep moving (which
could starve it). A scope not ready is skipped that round: the caller loads the others and tries it again the next
round. Nothing blocks, nothing waits, no time rule, and the lease is kept.

**A scope a dead write withheld** (the owner's ruling, 2026-12-11, option A). A write begun withheld that died part
way leaves every scope it touched withheld (``ScopeEpochs``' "A write begun withheld") until a later write touches it
and commits; so does a commit's withhold. Such a scope is held by the copy's label, and a held scope is not ready: but
only a load of it would release it, so it was never loaded again (reports' dev pods, 2026-12-11: the forecast states a
failed start-up load touched were left out of every later load). Why held is refused: L3 may hold what the dead write
wrote and the copy has not applied, and a removal of it (a run's markers) left out of the copy's held units would count
a unit L3 no longer holds, so a load could name an older unit of its group as let go and the group hold neither. A unit
it added that the copy lacks only names fewer drops (the decision is monotone). So :meth:`WriterDrops.ready` answers a
scope that is **only withheld** (the label's ``withheld``: no write in progress has touched it, and not the copy's lag
behind a commit: the copy holds it at its committed bound (``copy_follower._withheld_bounds``: its last committed
epoch, lowered to each pending holder's own last commit of it), every change it holds back of it a write's that never
committed it, ``CopyFollower._label``, which says so after any start, from the volume or a checkpoint) when the caller says its load **replaces** what the dead write left there (``replacing``) and hands
those prefixes to :meth:`WriterDrops.name` as ``replaces``: the units under them are taken out of the held units, as
for any replacing load, so the dead write's removals count for nothing. **The caller's duty**: its replaced prefixes
cover every unit the dead write may have removed in the scope (reports: the unfinished update's runs, each replaced
whole by its run markers ``{state, run_id}``). Answered for that call alone, never kept as ready: a later load not
replacing is refused again until the copy applies the releasing commit. Nor while this writer's own note holds a
commit touching the scope (the copy behind this writer's own commit, as before). The load's commit touches the scope
and releases it. Nothing is read for it: the label already carries the scopes, so a load with no scope withheld does
exactly what it did.

The dead write's own commits, once the copy has applied them, leave the note (reports' dev, 2026-12-13 05:41Z: an LSF
update died on an L3 statement timeout, the process stayed up, and its landed commits stayed noted for good, because
each touched a withheld scope; the loader leaves a noted state out of its loads, so it waited on itself). Such an entry
stands for rows the copy shows only after a later commit touches the scope: the rescue above, which replaces what the
dead write left, or another write, after which the copy is the truth. So a scope only withheld no longer keeps an
applied entry; an entry the copy has not applied is kept, and the refusal above still holds for it. Except the dead
write's own (reports' dev, 2026-12-14 03:13Z): the copy holds its changes back until a later write releases the scope,
so its mark never reaches them, and they stayed noted as behind the copy for good.

**A dead write's entries go by its write version, at once** (the owner's ruling of 2026-12-20). Every entry is noted
with the write version of the commit it stands for (:meth:`WriterDrops.committed`, :meth:`WriterDrops.removed`:
``write_version``), and the note keeps an index of its tokens by that version. When a write dies part way its writer
says so by the version alone (:meth:`WriterDrops.abandoned`), and every entry of that write leaves the note then, by
that key: no token list gathered through commit callbacks, no wait for the copy's label. Why (reports' prod,
2026-12-20, writes 4296 and 4309; the fourth return of the class after dev's 12-13 twice and 12-14): the dead write's
entries were named dead and were to go once the copy's label called every scope they touched only withheld, but the
copy's label kept the write's 368 scopes "held by a write in progress" after the close, so they never went, the loader
waited on its own last load for good, and only a lease move ended it. The dead write's parts were never visible (its
write stays withheld; readers keep the old rows), and the next load loads those runs again by key, replacing what the
dead write left, so nothing a reader sees is lost. A commit of that version told after the abandon is not noted. A
second write's entries are of another version and are never touched.

**A dead write's scopes** (the owner's ruling of 2026-12-20). Its entries leave the note at its abandon, so the note no
longer keeps its scopes out of a load; the scopes those entries touched are kept instead, until a later commit of this
writer's own touches each. :meth:`WriterDrops.ready` refuses such a scope, and one the label says only withheld, to a
load not replacing what the dead write left, a scope ready before included; a replacing load (the rescue) is let in
once the copy is caught up on the scope by the one rule (``scope_standing``: what it lacks there is only the dead
write's). Why: once a dead write's entries left by its version, the label alone was asked again of a kept-ready scope, and the label may still say the
dead write's scope held (not yet only withheld) after the abandon; and the readiness judged by the table's mark refused
the rescue too, a circular wait (reports' prod 2026-12-20, write 4309: every load refused on all 51 states). A dead
write's removal spanning every scope (the empty prefix: a reset) names no scope, so it makes **every** scope a dead
write's, each until a later commit of this writer's own touches it (one spanning every scope ends them all), under the
same rule. Why: it added no scope, so its scopes waited for the label's withheld alone, the gap the rule closes for the
per-scope entries (the per-scope rule's own report, 2026-12-20).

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
the label's position, ``WriterCopy.label_at``, was, in log positions, at the last check of a scope not ready yet; 0
once past it), by table and scope.

**A product's own decision** (the owner's ruling, 2026-12-09: extend this mechanism, do not build a second). A table
whose let-go rule is the product's own code, not a :class:`KeepNewestUnits` declared as data (reports'
``lsf_projections``: its runs let go whole by its retention rules, ``settle_rules.let_go_step``), hands its decision in
as a :class:`WriterDecision`; everything else above stands unchanged and is the same code: the note, its pruning by the
copy's mark and label, the takeover head read once from NATS, the readiness skip and its gauges, the removals
(:meth:`WriterDrops.removed`) and a load's replaced prefixes, the caller's duties. :class:`KeepNewestUnits` is now the
built-in decision of the same seam (:func:`_keep_newest_units`), made when no decision is handed: one note, one job
shape, one mechanism, and less code than a second path beside it would be. Its behaviour and its tests are unchanged.

- **What the product supplies** (:class:`WriterDecision`): ``job``, a module function run in a worker of the pod's
  compute pool (CPU work never runs in the serving process; pickled by name, as every pool job is); ``unit``, the
  columns a drop names, a leading slice of the table's key holding its scope column (reports: ``(join_state_code,
  run_id)``, a whole run); ``remembered``, each Arrow table its decision needs kept per unapplied commit, by name, with
  its declared Arrow schema (reports: the commit's runs-index entries and its figure holders; the built-in: the
  commit's held units); ``arguments``, small plain values the job is handed (pickled: a rule, a table's name).
- **What the job is handed and answers.** A :class:`Deciding`: the write's rows, the prefixes it replaces, the
  arguments, and the note's commits in the log's order, every table Arrow handed through the shared-arrow store
  (``tables=``, mapped in the worker, never pickled). It answers a :class:`Decided`: the units let go (the unit's
  columns, one row a unit), what to remember of this write (each table a declared name, cast to its declared schema in
  the worker; an undeclared name is refused), and its :class:`DropCounts`. :meth:`WriterDrops.name` hands back a
  :class:`NamedDrops` whose ``copy_only_prefixes`` ride the commit as today and whose ``remembered`` the caller's
  :meth:`WriterDrops.committed` notes under the commit's token.
- **The note, generally.** Per unapplied commit: its removals (prefixes, cleared scopes), the drops it named, and the
  decision's remembered tables. :meth:`Deciding.overlay` applies them over rows the job read from the copy, in the
  delta file's order (removals, then the commit's remembered rows, then its drops; the write's own replaced prefixes
  last): a table overlaid carries the unit's columns by name (reports' runs index and holders carry ``join_state_code``
  and ``run_id``). :meth:`Deciding.noted` hands the job each commit's remembered table of a name, for a decision that
  must find a let-go unit's other groups (the built-in's second pass; reports' whole-run check).
- **Every read by key.** :class:`Deciding` offers the copy only by key prefix (:meth:`Deciding.read`:
  ``shared_copy.keyed_version_prefix_rows`` by the rule the version recorded for the table's parts, its counts kept):
  there is no whole read to call. The mechanism's own reads stay as above: the change log's head, once an object's
  life (NATS, by the table's name); nothing else, and no L3. For a five-row write: reports' decision reads its runs
  index and holders by ``(tbl, join_state_code, office_key, model)``, the few groups the five rows write (each group's
  held runs and their figures' holders), and the copy's rows of the runs its first pass lets go by ``(join_state_code,
  run_id)`` to find their other groups (those runs' rows; the columns asked alone), then those groups' runs index and
  holders by the same group prefix. The built-in's are as above (its groups' held units; the let-go units' rows).
- **The bound.** A note entry is sized by its commit (the write's own remembered rows and drops, never the copy's or
  the table's), and is released at the first call after the copy's mark passes its token with none of its scopes held
  back. A load of many requests is one entry's rows, held at its newest token, each table handed to a decision once
  (:meth:`WriterDrops.committed`). So the note holds the commits this writer made that its copy has not applied: in
  steady running one or two. A caller loading back to back keeps it to about one load by leaving out a scope its own
  earlier load of is still noted (:attr:`WriterDrops.remembering`) until the copy applies that load.
  Nothing in it grows with viewers or with the table's size. If the copy stops applying, nothing here caps the note: it
  grows by one commit's rows a write until the copy catches up or the process restarts (a restart starts a new object,
  whose scopes wait for the takeover head: the readiness skip). That is a stalled follower, which the copy's own lag
  measures say; the note's size is a gauge here (``threetears_writer_drops_noted_rows``, by table) so it is seen.
- **The result's bound** (reports' first LSF pull of a large state, 2026-12-09: ``ResultFileTooBigError: table
  'kept_index' needs 1147872 bytes, more than one piece of 1048576 bytes``, on every retry). The job's result is
  written in pieces of 1 MiB; one table that passes a piece it is the only file of grows the piece, by the mechanism a
  copy's apply jobs use (``SharedArrowPool.run(result_grow_to=)``), up to what the decision states
  (:attr:`WriterDecision.most_bytes`). The product states it from its own write: the most rows one write of the table
  holds times its remembered bytes a row (reports: one remembered row a long row written, at most one load's 720,000
  rows). The built-in decision remembers one row a unit and states 1 MiB (``_BUILT_IN_MOST_BYTES``). A stated bound
  past a quarter of the pool's store (``shared_arrow.result_grow_to``: 2 GiB of reports' 8 GiB) is refused by
  :meth:`WriterDrops.name` before the job runs, saying how to fix it; a table past its stated bound fails the write,
  naming the bound. **Memory** (pods have no scratch disk: every result is shared memory): a grown table holds what it
  needs and an eighth more, from the job's end for as long as the note keeps its commit (until the copy's mark passes
  the commit's token: in steady running one or two commits), and each later decision of the table before then is
  handed a copy of it (``tables=``: a hand-off written by the serving process, freed when that job ends).
- **Page writes as well as file loads.** :meth:`WriterDrops.name` takes the write's rows as Arrow, whatever wrote
  them: a load of an export's files (``LoadDelta(copy_only_prefixes=)``) or a page's transaction
  (``CallerTransaction.record_copy_only_prefixes``); its commit then notes it the same way.

No new record, bucket, timer or poll: the seam adds a job argument and a note of named tables.

**Imports.** pyarrow, NumPy and DuckDB are optional extras of core, so the worker's half is imported guarded, as
``keep_units`` imports them: this module imports without them, and a call refuses, saying which is missing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from threetears.core.collections.delta_keep import KeepNewestUnits
from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.schema_backed import rail_arrow_types
from threetears.core.collections.scope_standing import ScopeStandings, scope_standings
from threetears.core.frozen_state import EMPTY, frozen, with_entry, without_entries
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
    from threetears.core.collections.keep_units import held_units_of, held_units_schema, units_let_go
    from threetears.core.collections.shared_copy import keyed_version_prefix_rows, recorded_rule
    from threetears.core.shared_arrow import ResultFileTooBigError, result_grow_to, version_files

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; every call refuses without it, saying so
    _PYARROW = False

if TYPE_CHECKING:
    from threetears.core.collections.keyed_parts import PrefixRows
    from threetears.core.collections.moved_rows import CopyAt
    from threetears.core.collections.schema_backed import TableSchema
    from threetears.core.shared_arrow import JobContext, SharedArrowPool, VersionFile

__all__ = [
    "Decided",
    "Deciding",
    "DropCounts",
    "LogHead",
    "NamedDrops",
    "NotedWhy",
    "ScopeNotReadyError",
    "WriterCopy",
    "WriterDecision",
    "WriterDrops",
    "WriterStanding",
]

#: the handed table of the load's rows, and of each pending commit's remembered tables (``note<i>kept_<name>``) and
#: drops (``note<i>drops``) and the removals it committed (``note<i>removed``, its key prefixes; ``note<i>cleared``, its
#: cleared scopes), each handed only when the commit has it; and the key prefixes the load itself replaces
#: (``replaces``), handed only when it names some
_ROWS: Final = "rows"
_REPLACES: Final = "replaces"
_NOTE: Final = "note"
_REMOVED: Final = "removed"
_CLEARED: Final = "cleared"
_KEPT: Final = "kept_"
#: the built-in decision's one remembered table: the load's own held units
_UNITS: Final = "units"
#: the result's tables: the units let go, and each remembered table (``kept_<name>``)
_DROPS: Final = "drops"
#: a result piece's bytes, reserved for every decision's job: a load's units and its drops are a few rows a group. A
#: table of the result past it grows its piece, up to the decision's own stated bound (:attr:`WriterDecision.most_bytes`)
_RESULT_PIECE_BYTES: Final = 1 << 20

#: the built-in decision's stated bound on one table of its result (:attr:`WriterDecision.most_bytes`): its one
#: remembered table is the load's held units, one row a unit (for reports' county projections, a race's run), and its
#: drops are fewer. A 40-run backfill of the largest state's every race is about 50 KB (reports' order 1b diagnosis,
#: 2026-12-09), so 1 MiB is twenty times that: no growth, as before
_BUILT_IN_MOST_BYTES: Final = _RESULT_PIECE_BYTES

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
_NOTED_ROWS = gauge(
    "threetears_writer_drops_noted_rows",
    description="the rows a table's writer keeps in its note of its own commits its copy has not applied (each "
    "commit's remembered rows, drops and removals); falls back as the copy applies them",
    label_names=("table",),
)


def _require_arrow() -> None:
    if not _PYARROW:
        raise ImportError("a writer names its drops in Arrow: install 3tears[arrow]")


@runtime_checkable
class LogHead(Protocol):
    """the change log's head for a table: the writer's generation source (``GenerationSource.current``), read from the
    epoch log in NATS. :class:`threetears.epoch.EpochGenerationSource` and a
    :class:`~threetears.core.backends.BrokerGenerationSource` over an epoch reader are.

    **Checked at start: ``reads_data``** (optional, not a member of this protocol, so a test's head needs none). Both
    sources above say, as a ``reads_data`` property, whether :meth:`current_data` answers for real: a
    ``BrokerGenerationSource`` only over a reader with ``read_data``, else every data head is refused and a takeover
    judges nothing. A consumer reads it as it starts and refuses the start when it is ``False``
    (``getattr(head, "reads_data", True)`` for a head that does not say)."""

    async def current(self, table_name: str) -> str:
        """the table's current generation, ``incarnation:sequence``: the sequence of its newest epoch in the log.

        :param table_name: the table
        :ptype table_name: str
        :return: the token
        :rtype: str
        """
        ...

    async def current_data(self, table_name: str) -> str:
        """the table's newest record that is not quiet-time cleanup's, ``incarnation:sequence`` (``:0`` for none): what
        a copy's mark of the table (``GenerationMarks.held_at``, its newest data record) is compared against. The same
        one keyed read a key as :meth:`current`.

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
    :ivar withheld: of ``held``, the scopes only withheld: a write that died part way (or a commit) withheld them and no
        write has touched them since (``EpochSnapshot.withheld``, carried by the label: ``PartialStamp.withheld``). A
        scope held by a write in progress, or by the copy's lag behind a commit, is never among them (the module's
        "A scope a dead write withheld"): the label names one only when the copy holds it at its committed bound,
        judged by the versions of the changes it holds back, whatever the copy started from (``CopyFollower._label``)
    :ivar labelled: the table's mark the label holds at (``HeldMarks.labelled``: at or past ``applied``, past it while
        nothing of the table is left but changes of scopes the label holds); None for ``applied``. What
        :meth:`WriterDrops.ready` judges each scope by, with ``held`` and ``withheld`` (``scope_standing``'s one rule;
        why: reports' prod 2026-12-20, write 4309)
    """

    copy: CopyAt
    applied: str | None
    held: frozenset[str] = frozenset()
    derived: bool = True
    withheld: frozenset[str] = frozenset()
    labelled: str | None = None

    @property
    def label_at(self) -> str | None:
        """the table's position the copy's label holds at: :attr:`labelled`, or :attr:`applied` when none is given.

        :return: the token
        :rtype: str | None
        """
        return self.applied if self.labelled is None else self.labelled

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
        withheld = frozenset(getattr(stamp, "withheld", frozenset())) & held
        labelled = getattr(marks, "labelled", None)
        return cls(
            copy=copy,
            applied=marks.get(table),
            held=held,
            derived=not settle_due,
            withheld=withheld,
            labelled=labelled.get(table) if isinstance(labelled, Mapping) else None,
        )


@dataclass(frozen=True, slots=True)
class NotedWhy:
    """why each scope of a writer's note is still noted (:meth:`WriterDrops.noted_why`), as the scopes are named
    (:meth:`WriterDrops.scope_of`). A scope in both kinds of entry is in :attr:`behind` alone: the copy's apply ends
    that wait first.

    :ivar behind: scopes of an entry whose token the label's position (``WriterCopy.label_at``, the one per-scope
        rule's) has not reached (or the copy has no position yet): the copy's next apply ends it, so a caller may wait
        for it
    :ivar held: scopes of entries the copy has applied, kept only because its label holds a scope of the entry for a
        write in progress (held, not only withheld): only that write's commit or abandon ends it, never the copy's
        apply, so a caller never waits on it blind
    """

    behind: frozenset[str] = frozenset()
    held: frozenset[str] = frozenset()

    @property
    def scopes(self) -> frozenset[str]:
        """every noted scope, of either why.

        :return: the scopes
        :rtype: frozenset[str]
        """
        return self.behind | self.held


@dataclass(frozen=True, slots=True)
class WriterStanding:
    """where :meth:`WriterDrops.ready` stands each scope asked, and why (:meth:`WriterDrops.standing`): the verdict
    ``ready`` answers by, never judged a second way. Every scope asked is in exactly one of :attr:`ready`,
    :attr:`underived`, :attr:`behind`, :attr:`held`, :attr:`withheld`, :attr:`dead` and :attr:`noted`;
    :attr:`replacing` is a part of :attr:`ready`.

    WHY (the owner's ruling of 2026-12-20: "behind" is judged per scope under one rule, no second rule anywhere): the
    verdict's inputs (the takeover head, the dead write's scopes) are the writer's own, so a caller saying why a scope
    waits had to infer it again against the live head, and said "behind" for a scope ``ready`` judged caught up.

    :ivar ready: answered ready: kept ready from before, caught up now, or let in to a load replacing what a dead write
        left (:attr:`replacing`)
    :ivar replacing: of :attr:`ready`, those answered for this call alone because the load replaces what a dead write
        left there
    :ivar underived: caught up and ready but for the copy's derived tables, not whole (its whole settle due)
    :ivar behind: the label's position (``WriterCopy.label_at``) is short of the takeover head: the copy's apply ends it
    :ivar held: the label holds it for a write in progress, or the copy is behind a commit of it
    :ivar withheld: the label says only withheld: caught up, what it lacks only a dead write's; refused to a load not
        replacing what that write left
    :ivar dead: caught up, but a dead write of this writer's touched it (:meth:`WriterDrops.abandoned`) and no later
        commit of its own has; refused to a load not replacing what that write left
    :ivar noted: a dead write's scope the load replaces, refused while a commit of this writer's own touching it is
        noted and not applied: the copy's apply ends it
    :ivar derived: whether the copy's derived tables are whole
    :ivar short: how far the label's position is short of the takeover head, in log positions (0 when nothing was
        judged against it)
    """

    ready: frozenset[str] = frozenset()
    replacing: frozenset[str] = frozenset()
    underived: frozenset[str] = frozenset()
    behind: frozenset[str] = frozenset()
    held: frozenset[str] = frozenset()
    withheld: frozenset[str] = frozenset()
    dead: frozenset[str] = frozenset()
    noted: frozenset[str] = frozenset()
    derived: bool = True
    short: int = 0


@dataclass(frozen=True, slots=True)
class DropCounts:
    """what naming one load's drops cost: counted, and timed in two numbers, the job's wait for a worker and the job's
    own time. The built-in decision's counts as said below; a product's decision (:class:`WriterDecision`) counts its
    own the same way: its group reads as the held reads, its read-back of let-go units as the unit reads,
    :meth:`Deciding.overlay`'s counts as the noted and removed. The two times are :meth:`WriterDrops.name`'s, whatever
    the decision (a decision's job leaves them 0).

    WHY timed (reports' dev replay, 2026-12-11, the pods' own logs): counted only, nothing said that a forecast update's
    naming waited 5-34 s for one of the pod's two shared workers, behind reader answers, report-data builds and file
    rewrites (up to ~9 s each), while the job itself was ~0.12 s a 1,000 rows: 179 s of a 189 s opening load. The
    writer then got a pool of its own (reports ``ComputeWorkers.writer_pool``); these say whether it waits.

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
    :ivar waited_seconds: the seconds the naming's job waited for a worker of its pool (``JobResult.waited_seconds``)
    :ivar job_seconds: the seconds the job took in its worker (``JobResult.cost.wall_seconds``)
    """

    groups: int = 0
    held_rows_read: int = 0
    held_parts_read: int = 0
    unit_rows_read: int = 0
    unit_parts_read: int = 0
    noted_units: int = 0
    removed_units: int = 0
    units_named: int = 0
    # timed, never compared: two namings of the same work are equal counts whatever the host's clock said
    waited_seconds: float = field(default=0.0, compare=False)
    job_seconds: float = field(default=0.0, compare=False)


@dataclass(frozen=True, slots=True)
class NamedDrops:
    """one load's drops: what rides its commit, and what the writer notes once it lands.

    :ivar copy_only_prefixes: each unit let go, its key prefix columns and values: ``LoadDelta(copy_only_prefixes=)``,
        ``CallerTransaction.record_copy_only_prefixes(collection, prefixes)``
    :ivar copy_only_scope: their scope for a table keyed without its scope; always None here (a scoped table's unit
        holds its scope column)
    :ivar drops: the same units, as Arrow (the unit's columns)
    :ivar units: the load's own held units, as Arrow, for the built-in decision (its remembered ``units``); None for a
        product's decision
    :ivar scopes: the scopes the load's rows hold
    :ivar counts: what naming them cost
    :ivar remembered: what the decision keeps of this load until the copy applies its commit, each table Arrow of its
        declared schema, by its declared name (:attr:`WriterDecision.remembered`): what :meth:`WriterDrops.committed`
        notes
    """

    copy_only_prefixes: tuple[Mapping[str, Any], ...]
    copy_only_scope: Any
    drops: Any
    units: Any
    scopes: frozenset[str]
    counts: DropCounts
    remembered: Mapping[str, Any] = field(default_factory=lambda: EMPTY)


@dataclass(frozen=True, slots=True)
class WriterDecision:
    """a product's own let-go decision, handed to :class:`WriterDrops` in place of a :class:`KeepNewestUnits` declared
    as data (the module's "A product's own decision"). The note, the takeover head, the readiness skip and the
    removals are :class:`WriterDrops`' own, unchanged; the decision is only what a write lets go and what to remember.

    :ivar job: the decision, a module function (pickled by name), run in a worker of the pod's compute pool:
        ``job(deciding) -> Decided``; reads the copy only through :meth:`Deciding.read` (by key prefix)
    :ivar unit: the columns a drop names, a leading slice of the table's key holding its scope column: each unit let go
        is one copy-only prefix of these columns
    :ivar remembered: what the decision needs kept of each write until the copy applies its commit, by name (an
        identifier), each with its declared Arrow schema (``pyarrow.Schema``): every table the job remembers is cast to
        it in the worker, and a name not declared is refused
    :ivar arguments: small plain values the job is handed (pickled): a rule, a table's name
    :ivar most_bytes: the most bytes one table of the job's result (its drops, or one remembered table) may take, as
        the product bounds it from its own write (the most rows one write of the table holds, times its remembered
        bytes a row): the module's "The result's bound". The job's result piece is reserved at 1 MiB and grows only
        for a table that needs it, up to this. A table past it fails the write, naming this bound; a bound past a
        quarter of the pool's store is refused by :meth:`WriterDrops.name` before the job runs. 1 MiB (no growth)
        unless stated
    """

    job: Callable[[Deciding], Decided]
    unit: tuple[str, ...]
    remembered: Mapping[str, Any]
    arguments: tuple[Any, ...] = ()
    most_bytes: int = _RESULT_PIECE_BYTES


@dataclass(frozen=True, slots=True)
class Decided:
    """what a decision's job answers for one write.

    :ivar drops: the units let go, the decision's unit columns (other columns are not read), one row a unit
    :ivar remembered: what to keep of this write until the copy applies its commit, by declared name (Arrow; a name
        left out keeps nothing)
    :ivar counts: what deciding cost, counted
    """

    drops: Any
    remembered: Mapping[str, Any]
    counts: DropCounts


@dataclass(frozen=True, slots=True)
class _Noted:
    """a commit of this writer its copy has not applied: what it removed (key prefixes, cleared scopes), what the
    decision remembered of its write, the units it dropped, and the scopes it touched. Applied in that order, as the
    commit's delta file is: its cleared prefixes first, then its rows, then its copy-only drops. Each table is Arrow,
    None (or absent) where the commit has none.

    :ivar remembered: the decision's remembered tables of the write, by name (:meth:`WriterDrops.committed`)
    :ivar drops: the load's units let go
    :ivar scopes: the scopes the commit touched, for the copy's held-back check
    :ivar removed: the key prefixes it removed (``arrow_keys.prefix_table_schema`` of the unit's columns)
    :ivar cleared: the scopes it cleared, one column: the table's scope column
    :ivar every_scope: whether a removal spans every scope (a prefix not naming the scope column: the empty prefix)
    :ivar load: the load whose remembered tables and drops this entry holds (:meth:`WriterDrops.committed`'s
        ``named``), so a later request of the same load moves them to its own token; None for an entry holding none
    :ivar write: the write version of the commit (``write_version``): the key :meth:`WriterDrops.abandoned` lets the
        entry go by; None for a caller naming none
    """

    remembered: Mapping[str, Any] = field(default_factory=lambda: EMPTY)
    drops: Any = None
    scopes: frozenset[str] = frozenset()
    removed: Any = None
    cleared: Any = None
    every_scope: bool = False
    load: NamedDrops | None = field(default=None, compare=False)
    write: int | None = None

    def rows(self) -> int:
        """the rows it keeps, every table's."""
        tables = [*self.remembered.values(), self.drops, self.removed, self.cleared]
        return sum(table.num_rows for table in tables if table is not None)


@dataclass(frozen=True, slots=True)
class _Answer:
    """what the worker's job answers beside its result tables (pickled back: small)."""

    prefixes: tuple[Mapping[str, Any], ...]
    scopes: tuple[str, ...]
    counts: DropCounts
    #: the names of the remembered tables written beside the drops
    remembered: tuple[str, ...] = ()


def _later(token: str, than: str) -> bool:
    """whether ``token`` is after ``than`` in one log (both ``incarnation:sequence``; tokens of two incarnations are
    not comparable: False)."""
    at, other = split_generation_token(token), split_generation_token(than)
    return at is not None and other is not None and at[0] == other[0] and at[1] > other[1]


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

    :param schema: the table's schema: it declares its state scope, and its rule (``delta_keep_units``) unless a
        decision is handed
    :ptype schema: TableSchema
    :param pool: a worker pool over the copy's store: its store's bound (``SharedArrowPool.max_bytes``) bounds what a
        decision's result may grow to. Give the writer a pool of its own (reports: one worker,
        ``ComputeWorkers.writer_pool``), never one shared with readers and file builds: a load awaits each naming, so
        a wait for a shared worker is the load's (:class:`DropCounts`' why: 5-34 s an update)
    :ptype pool: SharedArrowPool
    :param head: the change log's head for the table, read from NATS (the writer's generation source): read once, the
        takeover head
    :ptype head: LogHead
    :param decision: the product's own let-go decision (the module's "A product's own decision"); None for the rule the
        table declares as data (the built-in decision)
    :ptype decision: WriterDecision | None
    :raises ValueError: for a table declaring no rule as data and handed no decision, or both; for no state scope; for
        a decision whose unit is not a leading slice of the key holding the scope column, whose job is not a module
        function, whose remembered names are not identifiers, or whose stated bound is not positive
    """

    def __init__(
        self, schema: TableSchema, *, pool: SharedArrowPool, head: LogHead, decision: WriterDecision | None = None
    ) -> None:
        if schema.delta_state_scope is None:
            raise ValueError(f"{schema.name}: the writer names drops per scope: the table declares delta_state_scope")
        self._table = schema.name
        self._scope: tuple[str, str] = (schema.delta_state_scope[0], schema.delta_state_scope[1])
        self._key: tuple[str, ...] = tuple(schema.primary_key)
        if decision is None:
            decision = _keep_newest_decision(schema)
        elif schema.delta_keep_units is not None:
            raise ValueError(
                f"{schema.name}: a table declaring its keep rule as data is decided by it: hand no decision"
            )
        else:
            _check_decision(schema, decision)
        self._decision = decision
        self._unit: tuple[str, ...] = tuple(decision.unit)
        #: the unit's columns as Arrow fields, typed as the copy holds them: what a removal's prefixes are typed by.
        #: Without the arrow extra, empty: :meth:`removed` refuses first
        self._unit_fields: tuple[Any, ...] = ()
        if _PYARROW:
            types = rail_arrow_types([column for column in schema.columns if column.name in self._unit])
            self._unit_fields = tuple(pa.field(column, types[column]) for column in self._unit)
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
        #: the scopes the last :meth:`ready` answered only because the load replaces what a dead write left there (the
        #: module's "A scope a dead write withheld"): for the load named next alone, replaced whole by each call
        self._replacing: frozenset[str] = frozenset()
        #: the note's tokens by the write version of their commit (``write_version``): the key :meth:`abandoned` lets a
        #: dead write's entries go by. A read-only snapshot replaced whole with the note (:meth:`_note_entry`,
        #: :meth:`_let_go`), never changed in place
        self._writes: Mapping[int, frozenset[str]] = EMPTY
        #: the write versions the caller said died (:meth:`abandoned`): a commit of one told later is not noted.
        #: Replaced whole; one small int a dead write
        self._abandoned: frozenset[int] = frozenset()
        #: the scopes a dead write of this writer's touched (:meth:`abandoned`, from its entries' scopes) and no later
        #: commit of this writer's has since: a load not replacing what it left is refused there, a scope ready before
        #: included (the module's "A dead write's scopes"). Replaced whole; one a scope
        self._dead_scopes: frozenset[str] = frozenset()
        #: whether a dead write of this writer's removed every scope (the empty prefix): every scope is then a dead
        #: write's but those in :attr:`_dead_released`, which a later commit of its own touched since (the module's "A
        #: dead write's scopes"). Replaced whole
        self._dead_every = False
        #: the scopes a later commit of this writer's touched since a dead write's every-scope removal. Replaced whole;
        #: one a scope
        self._dead_released: frozenset[str] = frozenset()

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

    @property
    def remembering(self) -> frozenset[str]:
        """the scopes of the loads whose remembered rows the note holds: each a load of this writer its copy had not
        applied at the last :meth:`ready` or :meth:`name` (each prunes the note first). A caller that loads a scope
        only once its own earlier load of it is applied (reports' LSF pull leaves such a state out of a load, as it
        leaves out a state :meth:`ready` does not answer) keeps the note to about one load across back-to-back loads.

        :return: the scopes (:meth:`scope_of`)
        :rtype: frozenset[str]
        """
        return frozenset(scope for noted in self._note.values() if noted.remembered for scope in noted.scopes)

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

    def _entry_standing(self, copy: WriterCopy, token: str, noted: _Noted) -> ScopeStandings:
        """where the copy stands on ``noted``'s scopes against its own token, by THE rule (``scope_standing``: the
        label's position, ``WriterCopy.label_at``, and its held and withheld scopes), the one :meth:`_judged` stands a
        scope by: caught up or only withheld there, the copy holds the entry's commit. A removal spanning every scope
        is judged on every scope the label holds. Set algebra over the entry's few scopes: nothing read.

        WHY (the boundary review of 2026-12-20, reports' prod write 4310 after 4309's abandon): judged by the table's
        own mark (``WriterCopy.applied``), which stays short of the head while a dead write's changes wait in other
        scopes, a later commit of this writer's own stayed noted as behind for good, the loader waited on its own
        load, and the rescue of the rest was never planned: a second "behind" rule beside ``ready``'s.
        """
        scopes = noted.scopes | (copy.held if noted.every_scope else frozenset())
        return scope_standings(scopes, held=copy.held, withheld=copy.withheld, label_at=copy.label_at, head=token)

    def _prune(self, copy: WriterCopy) -> None:
        """let go of each noted commit the copy holds, each judged per scope by THE rule (:meth:`_entry_standing`),
        never by the table's own mark; start again (nothing noted, nothing ready) when the label's position is of
        another log than the note's (a restored log: its tokens are not comparable)."""
        mark = None if copy.label_at is None else split_generation_token(copy.label_at)
        if mark is None:
            return
        incarnation, _ = mark
        if self._incarnation is None:
            self._incarnation = incarnation
        if incarnation != self._incarnation:
            self._note = EMPTY
            self._writes = EMPTY
            self._dead_scopes = frozenset()
            self._dead_every = False
            self._dead_released = frozenset()
            self._ready = frozenset()
            self._takeover = None
            self._incarnation = incarnation
            self._noted_changed()
            return
        # the scopes that keep an applied entry: those the label holds for a write in progress, never those only
        # withheld. WHY (reports' dev, 2026-12-13 05:41Z, the forecast loader waiting on itself): an update died part
        # way, its scopes were withheld, and its landed commits stayed noted for good, because every withheld scope
        # counted as held; the loader leaves a noted state out of its loads, and only a load of it could release it. A
        # scope only withheld shows a commit only after a later write touches it and commits: a rescue, which replaces
        # what the dead write left (``ready``'s ``replacing``: its removals count for nothing), or another write, after
        # which the copy is the truth. A unit the dead write added that the copy lacks only names fewer drops (the
        # decision is monotone), and a group holds its state, so no other state's decision moves. The label says a
        # scope is only withheld only when the copy holds it at its committed bound (``CopyFollower._label``, by
        # ``copy_follower._withheld_bounds``): either its last label kept it there with nothing of it waiting, or every
        # change of it the copy still holds back is of a write version above that bound, a write that never committed it, with every commit of it at or
        # below heard (``CopyFollower._caught_withheld``; the owner's ruling of 2026-12-13: a row counts for a state
        # only once that state has committed at the row's own write). So it holds after a start from the volume, a
        # checkpoint or both (reports' dev, 2026-12-13 16:15Z: with the first rule alone both pods started from the
        # volume called 36 withheld states held for good, and the loader spun ~340 empty loads in ten minutes),
        # and a table's mark passes a commit only once nothing of it is left pending (``CopyFollower._marks_current``),
        # so a stale "withheld" never sits beside a live write's applied token (``test_copy_follower``'s
        # test_a_label_saying_only_withheld_never_sits_beside_a_mark_past_a_live_writes_commit). An entry not applied
        # yet is kept as before: ``ready`` still refuses a withheld scope it touches
        applied_tokens = [
            token
            for token, noted in self._note.items()
            if (at := split_generation_token(token)) is not None
            and at[0] == incarnation
            and not (standing := self._entry_standing(copy, token, noted)).behind
            and not standing.short
            and not standing.held
        ]
        # a dead write's own commits are not judged here: they left the note by their write version when the caller
        # said the write died (:meth:`abandoned`), never waiting for the label (the module's "A dead write's entries go
        # by its write version, at once")
        if applied_tokens:
            self._let_go(applied_tokens)

    def noted_why(self, copy: WriterCopy) -> NotedWhy:
        """why each scope of the note is still noted, once the note is pruned by ``copy``: the copy behind the entry's
        token (its next apply ends it), or the entry applied but kept because the label holds a scope of it for a write
        in progress (only that write's commit or abandon ends it). From memory alone: no L3, no NATS.

        WHY (reports' dev, 2026-12-13 05:41Z, the forecast loader waiting on itself): the loader waited for its copy
        whenever any state was noted, without asking whether the wait could end, and it never did. A caller waits only
        on :attr:`NotedWhy.behind`, and treats :attr:`NotedWhy.held` as something no wait ends. An entry whose scopes
        are all only withheld is not here at all (:meth:`_prune` lets it go): the label says only withheld only when
        the copy holds the scope at its committed bound, after any start (``CopyFollower._label``), so a dead
        write's withhold never reads as a write in progress (reports' dev, 2026-12-13 16:15Z).

        :param copy: the writer's copy now
        :ptype copy: WriterCopy
        :return: the noted scopes by why
        :rtype: NotedWhy
        """
        self._prune(copy)
        behind: set[str] = set()
        held: set[str] = set()
        for token, noted in self._note.items():
            # the prune's own verdict (THE rule, per scope): an entry kept is behind (the label's position short of
            # its token, or no position) or held (at it, a scope of it held for a write in progress). A dead write's
            # commits are never here: they left by their write version (:meth:`abandoned`)
            standing = self._entry_standing(copy, token, noted) if split_generation_token(token) else None
            (held if standing is not None and not standing.short else behind).update(noted.scopes)
        return NotedWhy(behind=frozenset(behind), held=frozenset(held - behind))

    def abandoned(self, write_version: int) -> tuple[str, ...]:
        """the write ``write_version`` of this writer died part way and will never commit (abandoned by its writer, or
        superseded): every entry noted under that version (:meth:`committed`, :meth:`removed`: ``write_version``)
        leaves the note now, by that key, applied by the copy or not, whatever the copy's label says; and a commit of
        that version told later is not noted. Memory only, nothing read.

        WHY (the owner's ruling of 2026-12-20, after reports' prod, writes 4296 at 02:11:55Z and 4309 at 02:36:30Z;
        the class's fourth return, after dev's 12-13 twice and 12-14): the dead write's entries were named dead by a
        token list the caller gathered from commit callbacks, and went only once the copy's label called every scope
        they touched only withheld. Prod's copy kept the write's 368 scopes "held by a write in progress" after the
        close, so the entries stayed, the loader waited on its own last load (``own_load``) for good, and only a lease
        move ended it. The dead write's parts were never visible (its write stays withheld: readers keep the old
        rows); the next load loads those runs again by key, replacing what it left. Entries of another write are of
        another version and are kept.

        **The caller's duty**: name only a write that will never commit, and note every commit with its write's version
        (a commit noted with none cannot be let go here: it waits for the copy as any commit does).

        :param write_version: the dead write's version
        :ptype write_version: int
        :return: the tokens let go, in the log's order
        :rtype: tuple[str, ...]
        """
        self._abandoned = self._abandoned | {write_version}
        tokens = self._writes.get(write_version, frozenset())
        gone = tuple(token for token in self._ordered() if token in tokens)
        if gone:
            # the scopes it touched stay refused to a load not replacing what it left (the module's "A dead write's
            # scopes"): its entries leave the note now, so the note no longer keeps them out
            self._dead_scopes = self._dead_scopes | frozenset(
                scope for token in gone for scope in self._note[token].scopes
            )
            if any(self._note[token].every_scope for token in gone):
                # a removal spanning every scope: every scope is the dead write's, a later commit's included
                self._dead_every = True
                self._dead_released = frozenset()
            self._let_go(gone)
        return gone

    def _note_entry(self, token: str, entry: _Noted) -> None:
        """the note with ``entry`` under ``token``, its write's index with it: both replaced whole.

        :raises ValueError: for a token already noted under another write version (a commit is of one write)
        """
        before = self._note.get(token)
        if before is not None and before.write is not None and entry.write is not None and before.write != entry.write:
            raise ValueError(
                f"{self._table}: commit {token} is noted as write {before.write}'s, not write {entry.write}'s"
            )
        if entry.write is None and before is not None:
            entry = replace(entry, write=before.write)
        self._note = with_entry(self._note, token, entry)
        if entry.write is not None:
            self._writes = with_entry(self._writes, entry.write, self._writes.get(entry.write, frozenset()) | {token})

    def _dead_among(self, scopes: frozenset[str]) -> frozenset[str]:
        """the scopes of ``scopes`` a dead write of this writer's holds (the module's "A dead write's scopes"): those
        its entries touched, and with a dead removal of every scope, each not touched by a later commit since. Set
        algebra over the scopes asked: nothing read."""
        every = scopes - self._dead_released if self._dead_every else frozenset()
        return (scopes & self._dead_scopes) | every

    def _dead_touched(self, scopes: frozenset[str], *, every_scope: bool = False) -> None:
        """a later commit of this writer's touched ``scopes`` (``every_scope``: all of them): what a dead write left
        there is replaced or committed over, so they are no longer a dead write's; the note keeps them out until the
        copy applies the commit."""
        if every_scope:
            self._dead_scopes = frozenset()
            self._dead_every = False
            self._dead_released = frozenset()
            return
        self._dead_scopes = self._dead_scopes - scopes
        if self._dead_every:
            self._dead_released = self._dead_released | scopes

    def _let_go(self, tokens: Sequence[str]) -> None:
        """the note without ``tokens``, each write's index without them: both replaced whole."""
        writes = {self._note[token].write for token in tokens if token in self._note}
        self._note = without_entries(self._note, tokens)
        for write in writes:
            if write is None:
                continue
            left = self._writes.get(write, frozenset()) - frozenset(tokens)
            self._writes = with_entry(self._writes, write, left) if left else without_entries(self._writes, (write,))
        self._noted_changed()

    def _noted_changed(self) -> None:
        """the note's size gauge, after the note changed (a sum over its few entries: no rows read)."""
        _NOTED_ROWS.labels(table=self._table).set(sum(noted.rows() for noted in self._note.values()))

    async def ready(self, copy: WriterCopy, scopes: Iterable[str], *, replacing: Iterable[str] = ()) -> frozenset[str]:
        """the scopes of ``scopes`` the copy is ready for: those whose drops :meth:`name` can name. A scope not ready
        is skipped this round (load nothing of it) and asked again the next.

        Each scope is judged by the one per-scope rule (:func:`~threetears.core.collections.scope_standing.scope_standings`
        over the label's ``held``, ``withheld`` and position, ``WriterCopy.label_at``), never by the table's own mark.
        A scope a dead write holds (``copy.withheld``, or a dead write of this writer's touched it: the module's "A dead
        write's scopes") is answered for this call alone when ``replacing`` names it and the copy is caught up on it:
        the load replaces what that write left there and hands :meth:`name` those prefixes (the module's "A scope a
        dead write withheld"); not when this writer's note holds a commit touching it, nor with the copy's held units
        not derived. So is a scope ready before that a dead write now holds: readiness is kept, but never past a dead
        write's hold. Why each scope stands where it does is :meth:`standing`'s, the same judgement.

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
        :param replacing: the scopes whose load replaces every unit a dead write may have removed there, those prefixes
            handed to :meth:`name` as ``replaces`` (the caller's duty)
        :ptype replacing: Iterable[str]
        :return: the ready ones
        :rtype: frozenset[str]
        :raises GenerationUnavailableError: when the log's head cannot be read
        """
        verdict = await self._judged(copy, scopes, replacing)
        # the gauges of each scope judged now (a scope kept ready from before is not judged again)
        for scope in sorted((verdict.ready - self._ready) | verdict.replacing):
            _SKIPPED.labels(table=self._table, scope=scope).set(0)
            _BEHIND.labels(table=self._table, scope=scope).set(0)
        for scope in sorted(frozenset(scopes) - verdict.ready):
            _SKIPPED.labels(table=self._table, scope=scope).set(1)
            _BEHIND.labels(table=self._table, scope=scope).set(verdict.short)
        self._ready = self._ready | (verdict.ready - verdict.replacing)
        self._replacing = verdict.replacing
        return verdict.ready

    async def standing(
        self, copy: WriterCopy, scopes: Iterable[str], *, replacing: Iterable[str] = ()
    ) -> WriterStanding:
        """where :meth:`ready` stands each of ``scopes`` on ``copy``, and why (:class:`WriterStanding`): the very
        judgement ``ready`` answers by, against the same takeover head and the same dead writes, so a caller saying why
        a scope waits never judges it a second way (the owner's ruling of 2026-12-20). Asked with the copy and
        arguments of a :meth:`ready` call, its :attr:`WriterStanding.ready` is that call's answer. Changes nothing
        ``ready`` would not: the note pruned by the copy, and the takeover head read once if no call has read it.
        Set algebra over the scopes asked, the label and the note: nothing else read.

        :param copy: the writer's copy now
        :ptype copy: WriterCopy
        :param scopes: the scopes the caller would load (:meth:`scope_of`)
        :ptype scopes: Iterable[str]
        :param replacing: as :meth:`ready`'s
        :ptype replacing: Iterable[str]
        :return: the verdict of each scope
        :rtype: WriterStanding
        :raises GenerationUnavailableError: when the log's head cannot be read
        """
        return await self._judged(copy, scopes, replacing)

    async def _judged(self, copy: WriterCopy, scopes: Iterable[str], replacing: Iterable[str]) -> WriterStanding:
        """the one judgement of :meth:`ready` and :meth:`standing` (:class:`WriterStanding`): the note pruned by
        ``copy``, the takeover head read once an object's life with a scope waiting, every scope stood by THE rule.

        :raises GenerationUnavailableError: when the log's head cannot be read
        """
        self._prune(copy)
        asked = frozenset(scopes)
        replaces = frozenset(replacing)
        # the scopes a dead write holds: those the label says only withheld, and those a dead write of this writer's
        # touched (:meth:`abandoned`) that no later commit of its own has. A scope ready before is judged again there.
        # WHY (reports' builder, 2026-12-13): readiness kept for the object's life judged the withhold only at a
        # scope's first ask, so in a process that stayed up a load not replacing what the dead write left went ahead:
        # drops named without those rows, and a commit releasing them part way. And (prod 2026-12-20, once abandoned writes left by version)
        # the dead write's entries leave the note at its abandon, before the copy's label may call its scopes only
        # withheld: judged by the label alone, a kept-ready scope it still held would be let in to a load not
        # replacing it. Only the dead write's hold is judged again; what the kept readiness protects stands (the
        # module's "Takeover and restart", the owner's rule of 2026-12-03: every later commit is this writer's own and
        # in its note, so a scope its own loads keep moving never waits again and cannot starve): a ready scope is never
        # judged again against the label's ``held`` (its own write in progress, the copy behind its own commit: the
        # note covers both) nor against a whole settle due, and the takeover head is not read again. Nothing read
        dead = self._dead_among(asked | replaces) | copy.withheld
        kept = (asked & self._ready) - dead
        waiting = asked - kept
        if not waiting:
            return WriterStanding(ready=kept, derived=copy.derived)
        if self._takeover is None:
            # the one read of the head (NATS): every commit this writer did not make is at or before it. The
            # table's newest DATA record, never its newest record of any kind. WHY (prod 2026-12-19,
            # lsf_county_projections: a history load stalled 8 hours, 35 states behind, both followers current):
            # the copy's mark is its newest data record (GenerationMarks.held_at), and quiet-time cleanup's records
            # only vouch, never move it; once a quiet table's newest record was cleanup's, every writer taking the
            # lease judged every state behind for ever, and no data write could land to move it. The fold made the
            # same mistake and was fixed the same way (owner's ruling 2026-12-15, run 27: newest_data_epochs)
            self._takeover = await self._head.current_data(self._table)
        # each scope by THE rule (``scope_standing``), never by the table's own mark. WHY (reports' prod,
        # 2026-12-20, write 4309 abandoned at 02:36:30Z, 4310 committing 119 of its 560 scopes): the table's mark
        # moves only once the whole table is current, and the dead write's changes stayed held back until a later
        # commit of each scope, so judged by that mark every state was behind, the replacing load that releases the
        # withhold among them: every load refused on all 51 states, 1,804 runs behind at 03:37Z
        rule: ScopeStandings = scope_standings(
            waiting, held=copy.held, withheld=copy.withheld, label_at=copy.label_at, head=self._takeover
        )
        # a dead write's scope whose load replaces what it left, and no commit of this writer's own touching it still
        # noted (the copy behind it): what the label and the note carry, nothing read
        noted = frozenset(scope for entry in self._note.values() for scope in entry.scopes)
        caught = rule.caught_up - dead
        replaced = ((dead & replaces) - noted) & (rule.caught_up | rule.withheld)
        could = caught | replaced
        refused = waiting - could
        # a dead write's scope refused: the label's only withheld, or caught up with a dead write of this writer's on it
        deads = refused & (rule.withheld | (rule.caught_up & dead))
        waits_own = deads & replaces & noted
        # a dead write's scope stays among the ready ones: once a commit touching it is applied and the label no longer
        # withholds it, it is ready again with no second read of the head (every later commit is this writer's own)
        return WriterStanding(
            ready=kept | (could if copy.derived else frozenset()),
            replacing=replaced if copy.derived else frozenset(),
            underived=frozenset() if copy.derived else could,
            behind=rule.behind,
            held=rule.held,
            withheld=(deads & rule.withheld) - waits_own,
            dead=deads - rule.withheld - waits_own,
            noted=waits_own,
            derived=copy.derived,
            short=rule.short,
        )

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
        :raises ScopeNotReadyError: when the rows hold a scope :meth:`ready` has not answered, or one it answered only
            as replacing that ``replaces`` names no prefix of
        :raises LookupError: when the copy's version holds no held-units table of the table
        :raises ValueError: also for a decision stating a result bound (:attr:`WriterDecision.most_bytes`) past what a
            result may grow to in the pool's store (a quarter of it), before the job runs
        :raises ResultFileTooBigError: when one table of the job's result passes the decision's stated bound
        """
        _require_arrow()
        if not rows.num_rows:
            raise ValueError(f"{self._table}: a load writing no row of the table names no drops")
        replaced, touched, every_scope = self._unit_prefixes(replaces)
        self._prune(copy)
        handed: dict[str, Any] = {_ROWS: rows}
        if replaced is not None:
            handed[_REPLACES] = replaced
        order = self._ordered()
        kept: list[tuple[str, ...]] = []
        for at, token in enumerate(order):
            noted = self._note[token]
            for part, table in ((_REMOVED, noted.removed), (_CLEARED, noted.cleared), (_DROPS, noted.drops)):
                if table is not None:
                    handed[f"{_NOTE}{at}{part}"] = table
            for name, table in sorted(noted.remembered.items()):
                handed[f"{_NOTE}{at}{_KEPT}{name}"] = table
            kept.append(tuple(sorted(noted.remembered)))
        decision = self._decision
        grow_to = self._grow_to()
        try:
            done = await self._pool.run(
                let_go_job,
                decision.job,
                decision.arguments,
                dict(decision.remembered),
                copy.copy.root,
                copy.copy.version,
                self._table,
                self._unit,
                self._scope,
                tuple(kept),
                read=False,
                tables=handed,
                result_pieces=_RESULT_PIECE_BYTES,
                result_grow_to=grow_to,
            )
        except ResultFileTooBigError as exc:
            raise ResultFileTooBigError(
                f"{self._table}: the writer's decision states at most {decision.most_bytes} bytes a result table "
                "(WriterDecision.most_bytes: state the product's true bound for one write, or remember less a write), "
                "and one table of this write's result",
                exc.needs,
                exc.bound,
            ) from exc
        answer: _Answer = done.value
        segment = done.segment
        if segment is None:
            raise RuntimeError(f"{self._table}: the drops' job wrote no result")
        try:
            # kept past the close, the tables keep their files (the store counts them) until the note lets them go
            drops = segment.tables[_DROPS]
            remembered = {name: segment.tables[f"{_KEPT}{name}"] for name in answer.remembered}
        finally:
            # awaited, off the loop: a result closed on the loop thread frees and sweeps there (cut_updates'
            # ``_read_and_write``: such closes were 228 of 283 loop stalls measured on a replayed night)
            await segment.aclose()
        # a scope answered only as replacing (ready's ``replacing``) is named only with prefixes of it replaced
        replacing = frozenset(scope for scope in self._replacing if every_scope or scope in frozenset(touched))
        # a ready scope a dead write now holds (the label's withheld, or a dead write of this writer's touched it, every
        # scope for its removal of every scope) is refused too, unless replaced: as ready answers it (its WHY)
        named_scopes = frozenset(answer.scopes)
        dead = self._dead_among(named_scopes) | copy.withheld
        refused = sorted(named_scopes - (self._ready - dead) - replacing)
        if refused:
            raise ScopeNotReadyError(self._table, refused)
        return NamedDrops(
            copy_only_prefixes=answer.prefixes,
            copy_only_scope=None,
            drops=drops,
            units=remembered.get(_UNITS) if decision.job is _keep_newest_units else None,
            scopes=frozenset(answer.scopes),
            counts=replace(answer.counts, waited_seconds=done.waited_seconds, job_seconds=done.cost.wall_seconds),
            remembered=remembered,
        )

    def committed(self, named: NamedDrops, token: str, *, write_version: int | None = None) -> None:
        """note a commit of ``named``'s load (its token of the table) until the copy applies it: its drops and what the
        decision remembered of it (``named.remembered``; for the built-in decision, ``named.units`` when nothing else
        is). A removal noted at the same token (:meth:`removed`, either call first) is kept and applies before the
        load's remembered rows, as the commit's delta file's cleared prefixes apply before its rows. A table of no row
        keeps nothing.

        **A load committing in several requests is noted once** (the owner's ruling, 2026-12-09, from the backfill's
        memory kill). The store calls this at each of the load's commits with the same ``named`` (``load_files
        (on_commit=)``: about 20 requests a large load). The load's remembered tables and drops are kept under its
        newest token noted so far only, moved there from the token before; every other token of the load keeps its
        scopes (and any removal noted at it), so the prune still waits for each. Why the newest token: the load's rows
        land over all its requests and its drops ride its last (``load_files``' "Rows dropped from the copy only"), so
        the copy holds the whole load only once its mark passes the newest, and the entry there is the last of the
        load's to go: kept there, the remembered rows count until exactly then, as when each token held them. The
        overlay is unchanged but for repeats: each token held the same table, so every copy after the first added
        rows already added (and a drop already taken out), and the note held, and every decision was handed, one copy
        a request (3,276,624 noted rows for a load remembering 136,526, in 24 requests). A token older than the one
        holding the load (a request whose commit is told late) adds its scopes alone. If the copy applied the token
        holding the load before a later request is told, the later one notes the load whole, as a first. Why it was
        noted at each before: the first form (2026-12-03) says only "noted at each (or at its last, which carries the
        drops)". The store tells every commit and cannot tell which is the load's last, and the load must stay noted
        until the copy applies its last request; noting it whole at each did that, at the cost above.

        :param named: the load's drops, as :meth:`name` answered
        :ptype named: NamedDrops
        :param token: the commit's generation token of the table
        :ptype token: str
        :param write_version: the write the commit is of: the key a dead write's entries leave the note by
            (:meth:`abandoned`). A commit of a write already abandoned is not noted
        :ptype write_version: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: for a token that is not ``incarnation:sequence``; for a remembered table of a name the
            decision does not declare; for a token noted under another write version
        """
        remembered = dict(named.remembered)
        if not remembered and named.units is not None and self._decision.job is _keep_newest_units:
            remembered = {_UNITS: named.units}
        undeclared = sorted(set(remembered) - set(self._decision.remembered))
        if undeclared:
            raise ValueError(f"{self._table}: the decision remembers no table named {undeclared}")
        self._noting(token)
        if write_version is not None and write_version in self._abandoned:
            # a commit of a dead write told after its abandon: its parts are never visible, and the next load loads
            # those runs again (the module's "A dead write's entries go by its write version, at once")
            return
        # a later commit of a dead write's scope: what it left there is replaced (the rescue) or committed over; the note
        # keeps the scope out until the copy applies it
        self._dead_touched(named.scopes)
        note = self._note
        noted = note.get(token, _Noted())
        # the token now holding this load's tables, if a request of it is noted already (a few entries: no rows read)
        holder = next((at for at, entry in note.items() if entry.load is named and at != token), None)
        if holder is not None and _later(holder, token):
            # an earlier request of a load a later one holds: its scopes alone, so the prune waits for it too
            self._note_entry(token, replace(noted, scopes=noted.scopes | named.scopes, write=write_version))
            self._noted_changed()
            return
        if holder is not None:
            # moved to this later request: the earlier keeps its scopes, its write and any removal noted at it
            self._note = with_entry(note, holder, replace(note[holder], remembered=EMPTY, drops=None, load=None))
        entry = replace(
            noted,
            remembered=frozen(
                (name, table) for name, table in remembered.items() if table is not None and table.num_rows
            ),
            drops=named.drops if named.drops is not None and named.drops.num_rows else None,
            scopes=noted.scopes | named.scopes,
            load=named,
            write=write_version,
        )
        self._note_entry(token, entry)
        self._noted_changed()

    def removed(
        self,
        token: str,
        *,
        prefixes: Sequence[Mapping[str, Any]] = (),
        scopes: Iterable[str] = (),
        write_version: int | None = None,
    ) -> None:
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
        :param write_version: the write the commit is of, as :meth:`committed` takes it (a replaced prefixes' delete
            committed before its load's requests is the load's write)
        :ptype write_version: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: for a token that is not ``incarnation:sequence``; for no prefix and no scope; for a prefix
            that is not a leading slice of the unit (one wider than the unit removes part of a unit, whose other rows
            may still hold it, and is not a unit's removal); for a scope not of this table's naming; for a token noted
            under another write version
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
        if write_version is not None and write_version in self._abandoned:
            # a removal of a dead write told after its abandon: not noted, as :meth:`committed`
            return
        # a later commit of a dead write's scope, as :meth:`committed`'s: the note keeps it out until the copy applies it
        self._dead_touched(frozenset(touched), every_scope=every_scope)
        scope_rows = None
        if values:
            kind = self._unit_fields[self._unit.index(column)].type
            scope_rows = pa.table({column: pa.array(values, pa.string()).cast(kind)})
        noted = self._note.get(token, _Noted())
        entry = replace(
            noted,
            scopes=noted.scopes | frozenset(touched),
            removed=_joined(noted.removed, removed),
            cleared=_joined(noted.cleared, scope_rows),
            every_scope=noted.every_scope or every_scope,
            write=write_version,
        )
        self._note_entry(token, entry)
        self._noted_changed()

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
        unit = self._unit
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

    def _grow_to(self) -> int:
        """the most one table of the decision's result may grow its piece to: the decision's stated bound, refused
        here, before any job runs, when it passes what a pool job's result may grow to in the pool's store
        (``shared_arrow.result_grow_to``: a quarter of it). The module's "The result's bound".

        :raises ValueError: for a stated bound past that
        """
        most = self._decision.most_bytes
        store = self._pool.max_bytes
        bound = result_grow_to(store, _RESULT_PIECE_BYTES)
        if most > bound:
            raise ValueError(
                f"{self._table}: the writer's decision states {most} bytes a result table (WriterDecision.most_bytes), "
                f"more than a pool job's result may grow to in this pod's store: {bound} bytes, a quarter of its "
                f"{store}. To fix: remember less a write (fewer or narrower remembered columns, or a smaller write), or "
                "give the pod's shared-memory store more room (its maxBytes)"
            )
        return max(most, _RESULT_PIECE_BYTES)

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


def _keep_newest_decision(schema: TableSchema) -> WriterDecision:
    """the built-in decision: the table's :class:`KeepNewestUnits` declared as data, its unit its drops' columns, the
    load's held units remembered (of the held-units table's schema), decided by :func:`_keep_newest_units`.

    :raises ValueError: for a table declaring no rule as data
    """
    rule = schema.delta_keep_units
    if rule is None:
        raise ValueError(f"{schema.name}: the writer names drops for a table declaring its keep rule as data")
    # without the arrow extra no schema can be made, and every call refuses first
    units = held_units_schema(rule, pa.schema(list(rail_arrow_types(schema.columns).items()))) if _PYARROW else None
    return WriterDecision(
        job=_keep_newest_units,
        unit=tuple(rule.unit),
        remembered={_UNITS: units},
        arguments=(rule.plain(), KeepNewestUnits.held_name(schema.name)),
        most_bytes=_BUILT_IN_MOST_BYTES,
    )


def _check_decision(schema: TableSchema, decision: WriterDecision) -> None:
    """refuse a product's decision this table cannot be decided by, where it is handed, never first in a worker.

    :raises ValueError: as :class:`WriterDrops` says
    """
    key = tuple(schema.primary_key)
    unit = tuple(decision.unit)
    if not unit or unit != key[: len(unit)]:
        raise ValueError(f"{schema.name}: a decision's unit {list(unit)} is a leading slice of the key {list(key)}")
    if schema.delta_state_scope is not None and schema.delta_state_scope[0] not in unit:
        raise ValueError(f"{schema.name}: a decision's unit {list(unit)} holds the scope column")
    if "<" in getattr(decision.job, "__qualname__", "<") or not getattr(decision.job, "__module__", None):
        raise ValueError(f"{schema.name}: a decision's job is a module function (a worker runs it, pickled by name)")
    for name in decision.remembered:
        if not name.isidentifier():
            raise ValueError(f"{schema.name}: a decision's remembered table is named by an identifier, not {name!r}")
    if decision.most_bytes <= 0:
        raise ValueError(
            f"{schema.name}: a decision's result bound is a positive count of bytes, not {decision.most_bytes}"
        )


# -- in a worker --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Pending:
    """a pending commit as the job is handed it: its removed prefixes, its cleared scopes, its remembered tables by
    name, its drops (each Arrow, None or absent where it has none)."""

    removed: Any
    cleared: Any
    remembered: Mapping[str, Any]
    drops: Any


class Deciding:
    """what a decision's job (:attr:`WriterDecision.job`) is handed, in a worker: the write's rows, the prefixes it
    replaces, the decision's arguments, the note's commits in the log's order, and the writer's copy's version, read
    only by key prefix. Made by :func:`let_go_job`; a job never makes one.

    :ivar rows: the write's rows of the table (every column, as the copy holds them)
    :ivar replaced: the key prefixes the write replaces (``arrow_keys.prefix_table_schema`` of the unit's columns),
        None for none: :meth:`overlay` takes them out last
    :ivar arguments: the decision's arguments (:attr:`WriterDecision.arguments`)
    :ivar table: the table
    :ivar unit: the drops' columns (:attr:`WriterDecision.unit`)
    :ivar scope_column: the table's scope column
    """

    __slots__ = (
        "_files",
        "_pending",
        "_root",
        "_version",
        "arguments",
        "replaced",
        "rows",
        "scope_column",
        "table",
        "unit",
    )

    def __init__(
        self,
        *,
        rows: Any,
        replaced: Any,
        arguments: tuple[Any, ...],
        table: str,
        unit: tuple[str, ...],
        scope_column: str,
        root: str,
        version: str,
        pending: Sequence[_Pending],
    ) -> None:
        self.rows = rows
        self.replaced = replaced
        self.arguments = arguments
        self.table = table
        self.unit = unit
        self.scope_column = scope_column
        self._root = root
        self._version = version
        self._pending = tuple(pending)
        # the version's manifest, read once a job (no part mapped): each read finds its table's parts in it
        self._files: Mapping[str, VersionFile] = version_files(root, version)

    def read(self, table: str, prefixes: Any, *, columns: Sequence[str] | None = None) -> PrefixRows:
        """every row of ``table`` in the copy's version whose key starts with an asked prefix: the parts that can hold
        each searched, never read whole (``shared_copy.keyed_version_prefix_rows``), by the rule the version recorded
        for the table's parts (``shared_copy.recorded_rule``; a table holding no part and recording none answers
        nothing). The one way a decision reads the copy.

        :param table: the table (the decided table, or one the copy derives beside it)
        :ptype table: str
        :param prefixes: the asked prefixes, the table's first key columns, no other (one width)
        :ptype prefixes: pyarrow.Table
        :param columns: the columns answered; None for every column
        :ptype columns: Sequence[str] | None
        :return: the rows found and what the read cost (``counts.taken`` rows, ``counts.parts_mapped`` parts)
        :rtype: PrefixRows
        :raises LookupError: as ``recorded_rule`` and ``keyed_version_prefix_rows`` raise
        """
        rule = recorded_rule(self._files, table, asked=list(prefixes.column_names))
        return keyed_version_prefix_rows(self._root, self._version, rule, prefixes, columns=columns, files=self._files)

    def noted(self, name: str) -> tuple[Any, ...]:
        """each pending commit's remembered table of ``name``, in the log's order (those that have one).

        :param name: the remembered table's name
        :ptype name: str
        :return: the tables
        :rtype: tuple[pyarrow.Table, ...]
        """
        return tuple(pending.remembered[name] for pending in self._pending if name in pending.remembered)

    def overlay(self, rows: Any, name: str, *, among: tuple[Any, Sequence[str]] | None = None) -> tuple[Any, int, int]:
        """``rows`` (read from the copy) as they stand once every pending commit applies, then the write's own
        removals: each commit in the log's order, as its delta file applies, its removals taken out (its prefixes, each
        width matched on the unit's leading columns; its cleared scopes), its remembered rows of ``name`` added, its
        drops taken out (by the unit's columns); then the write's replaced prefixes taken out. ``rows`` and the
        remembered tables carry the unit's columns by name. A filter of rows already read: no read of its own.

        :param rows: the rows read from the copy
        :ptype rows: pyarrow.Table
        :param name: the remembered table added (:attr:`WriterDecision.remembered`)
        :ptype name: str
        :param among: keys and their columns: only the remembered rows of those keys are added (the groups read);
            None for all
        :ptype among: tuple[pyarrow.Table, Sequence[str]] | None
        :return: the rows, how many remembered rows were added, how many rows the removals took out
        :rtype: tuple[pyarrow.Table, int, int]
        """
        counted = taken = 0
        names = rows.schema.names
        for pending in self._pending:
            before = rows.num_rows
            rows = _without_removed(rows, pending.removed, pending.cleared, self.scope_column)
            taken += before - rows.num_rows
            noted = pending.remembered.get(name)
            if noted is not None:
                if among is not None:
                    keys, columns = among
                    noted = noted.take(pa.array(rows_named(noted, keys, columns), pa.int64()))
                if noted.num_rows:
                    counted += noted.num_rows
                    rows = pa.concat_tables([rows, noted.select(names).cast(rows.schema)])
            if pending.drops is not None and pending.drops.num_rows and rows.num_rows:
                rows = rows.take(rows_not_named(rows, pending.drops, self.unit))
        rows = rows.combine_chunks()
        if self.replaced is None:
            return rows, counted, taken
        before = rows.num_rows
        rows = _without_removed(rows, self.replaced, None, self.scope_column)
        return rows.combine_chunks(), counted, taken + before - rows.num_rows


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


def _keep_newest_units(deciding: Deciding) -> Decided:
    """the built-in decision: the units a :class:`KeepNewestUnits` lets go once the write's rows are written.

    The groups the load writes are read from the copy's held units by key prefix, the note and the load's replaced
    prefixes overlaid; the units the decision lets go are read from the copy's table by their key prefix, and any group
    of theirs not read yet (in the copy or the note) is read and the decision made again over it, so a unit another
    group keeps is never named. Remembers the load's own held units.
    """
    plain, held_table = deciding.arguments
    rule = KeepNewestUnits.of(plain)
    units = held_units_of(rule, deciding.rows)
    groups = distinct_keys(units, rule.group)
    # each table read by the rule its version's parts were cut by (the version's manifest once, each table's columns
    # file's footer, no part), never the copy's backend's rule of the moment, which a re-rule puts ahead of the parts
    # until the table's next change re-cuts them (``shared_copy.recorded_rule``, 2026-12-03); a table holding no part
    # and recording no rule (a consumer's first version) read as held whole by the columns asked: no unit held, no part
    # mapped (``shared_copy.recorded_rule``'s ``asked``)
    read = deciding.read(held_table, groups)
    held = read.rows.combine_chunks()
    held_rows, held_parts = read.counts.taken, read.counts.parts_mapped
    combined, noted, taken = deciding.overlay(held, _UNITS, among=(groups, rule.group))
    gone = units_let_go(rule, combined, units)
    unit_rows = unit_parts = 0
    if gone.num_rows:
        # a unit let go may lie in a group the load does not write, which may keep it: its groups found from its rows in
        # the copy (by its key prefix) and in the note, any not read yet read, and the decision made again over them
        found = deciding.read(deciding.table, gone)
        unit_rows, unit_parts = found.counts.taken, found.counts.parts_mapped
        theirs = [distinct_keys(held_units_of(rule, found.rows.combine_chunks()), rule.group)]
        for noted_units in deciding.noted(_UNITS):
            of_gone = noted_units.take(pa.array(rows_named(noted_units, gone, rule.unit), pa.int64()))
            theirs.append(distinct_keys(of_gone, rule.group).cast(groups.schema))
        others = distinct_keys(pa.concat_tables([each.cast(groups.schema) for each in theirs]), rule.group)
        others = others.take(rows_not_named(others, groups, rule.group))
        if others.num_rows:
            more = deciding.read(held_table, others)
            held_rows, held_parts = held_rows + more.counts.taken, held_parts + more.counts.parts_mapped
            every = pa.concat_tables([groups, others])
            combined, noted, taken = deciding.overlay(
                pa.concat_tables([held, more.rows.combine_chunks().cast(held.schema)]),
                _UNITS,
                among=(every, rule.group),
            )
            again = units_let_go(rule, combined, units)
            gone = gone.take(pa.array(rows_named(gone, again, rule.unit), pa.int64()))
    return Decided(
        drops=gone,
        remembered={_UNITS: units},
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


def let_go_job(
    context: JobContext,
    job: Callable[[Deciding], Decided],
    arguments: tuple[Any, ...],
    remembered: Mapping[str, Any],
    root: str,
    version: str,
    table: str,
    unit: tuple[str, ...],
    scope: tuple[str, str],
    kept: tuple[tuple[str, ...], ...],
) -> _Answer:
    """one write's drops, in a worker of the copy's ``SharedArrowPool`` (``read=False``; the caller leases
    ``version``): the decision's ``job`` over a :class:`Deciding`. Handed: the write's rows, each pending commit's
    removals, remembered tables and drops in the log's order, and the prefixes the write replaces. Writes the units let
    go (the unit's columns) and each remembered table, cast to its declared schema; answers the drops as prefixes, the
    rows' scopes, what it cost and the remembered names.

    :param context: the job's handed tables and result slot
    :ptype context: JobContext
    :param job: the decision (:attr:`WriterDecision.job`)
    :ptype job: Callable[[Deciding], Decided]
    :param arguments: its arguments
    :ptype arguments: tuple
    :param remembered: each remembered name's declared schema (None: kept as the job writes it)
    :ptype remembered: Mapping[str, pyarrow.Schema | None]
    :param root: the copy's store's directory
    :ptype root: str
    :param version: the version, leased by the caller
    :ptype version: str
    :param table: the table
    :ptype table: str
    :param unit: the drops' columns
    :ptype unit: tuple[str, ...]
    :param scope: the table's scope column and its scopes' prefix
    :ptype scope: tuple[str, str]
    :param kept: each pending commit's remembered names, in the log's order
    :ptype kept: tuple[tuple[str, ...], ...]
    :return: the drops as prefixes, the scopes, the counts, the remembered names
    :rtype: _Answer
    :raises ValueError: when the job is handed no rows or given no result slot; when the decision's drops lack a unit
        column or it remembers a name not declared
    :raises LookupError: as :meth:`Deciding.read` raises
    """
    _require_arrow()
    if context.tables is None or _ROWS not in context.tables.tables or context.result is None:
        raise ValueError("a load's drops are named from its handed rows into a result slot")
    tables = context.tables.tables
    rows = tables[_ROWS]
    pending = [
        _Pending(
            removed=tables.get(f"{_NOTE}{at}{_REMOVED}"),
            cleared=tables.get(f"{_NOTE}{at}{_CLEARED}"),
            remembered={name: tables[f"{_NOTE}{at}{_KEPT}{name}"] for name in names},
            drops=tables.get(f"{_NOTE}{at}{_DROPS}"),
        )
        for at, names in enumerate(kept)
    ]
    column, prefix = scope
    deciding = Deciding(
        rows=rows,
        replaced=tables.get(_REPLACES),
        arguments=arguments,
        table=table,
        unit=unit,
        scope_column=column,
        root=root,
        version=version,
        pending=pending,
    )
    decided = job(deciding)
    missing = [name for name in unit if name not in decided.drops.column_names]
    if missing:
        raise ValueError(f"{table}: a decision's drops name every unit column; {missing} missing")
    undeclared = sorted(set(decided.remembered) - set(remembered))
    if undeclared:
        raise ValueError(f"{table}: the decision remembers no table named {undeclared}")
    drops = decided.drops.select(list(unit)).combine_chunks()
    written: dict[str, Any] = {_DROPS: drops}
    for name, made in sorted(decided.remembered.items()):
        declared = remembered[name]
        written[f"{_KEPT}{name}"] = (
            made if declared is None else made.select(declared.names).cast(declared)
        ).combine_chunks()
    scopes = tuple(f"{prefix}{value}" for value in pc.unique(rows.column(column)).to_pylist())
    with context.result.writing() as step:
        step(written)
    return _Answer(
        prefixes=tuple(drops.to_pylist()),
        scopes=scopes,
        counts=decided.counts,
        remembered=tuple(sorted(decided.remembered)),
    )
