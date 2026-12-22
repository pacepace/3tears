"""a table's write generation: the source that moves it, what a collection declares, and a pod's mark.

A collection that caches "this key exists in no tier" has to know when that answer stops being
true. It cannot learn that from the key: a writer in another pod, or another principal, commits
the row somewhere the reader's cache never sees, and every per-key signal can race the marker it
should invalidate. What it can learn instead is whether ANY write to the table committed since the
answer was cached. A reader stamps each absence with the table's generation, read before the L3
lookup that found nothing; a writer advances the generation after its L3 commit. An absence whose
stamp is not the current generation is no longer trusted -- whatever the timing of the writes,
broadcasts or clocks involved.

The same generation answers a second question: "is this pod's cache of the table behind". A pod
that follows a table keeps a :class:`GenerationMarks` mark for it -- the last generation whose
writes it has accounted for -- and every row broadcast names the generation its write advanced to
and how many rows that advance covered. A pod that has heard every row of every advance up to the
table's current generation is not behind; one that has not reads the change record of each advance
it missed (:mod:`threetears.core.collections.epoch_change`) and evicts exactly those rows. It never
drops the table for a gap; a record it cannot read leaves it behind, serving what it holds.

The protocol, the declaration and the mark live here, in core, because
:class:`~threetears.core.collections.base.BaseCollection` and
:class:`~threetears.core.collections.registry.CollectionRegistry` consume them and core may not
import the packages that implement the source. ``threetears.epoch`` provides the platform
implementation over its epoch bucket, and the pass that judges a mark against it.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from threetears.core.backends.broker_generation import (
    named_commit_s_max,
    named_commit_s_min,
    named_commit_scopes,
    named_delta_files,
    named_listed_tables,
    named_unconfirmed_delta_files,
    note_advanced_generation,
    taken_statement_stamp,
)
from threetears.core.collections.epoch_change import (
    RESET_REASON,
    advance_recording,
    records_changes,
    split_generation_token,
)
from threetears.core.collections.undeclared_tables import report_undeclared_table
from threetears.core.frozen_state import frozen, hashed_map, with_entry, without_entry
from threetears.observe import FrozenWeakSet
from threetears.core.tenancy import TENANCY_UNDECLARED, Tenancy, owner_reads, record_tenant, rows_with_tenants
from threetears.core.exceptions import GenerationUnavailableError, SchemaTenantUnknownError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from threetears.core.collections.epoch_change import ChangedRow, OwedKind

__all__ = [
    "L2_WRITE_GENERATION",
    "WRITE_GENERATION",
    "WRITE_GENERATION_UNDECLARED",
    "CollectionClasses",
    "GenerationMarks",
    "HeldMarks",
    "GenerationSource",
    "GenerationVerdict",
    "L2WriteGeneration",
    "NoWriteGeneration",
    "READS_GENERATIONS_ATTRIBUTE",
    "UndeclaredWriteGeneration",
    "WriteGeneration",
    "WriteGenerationDeclaration",
    "advance_for_write",
    "announce_unheard_writes",
    "collection_classes",
    "note_generation_class",
    "primary_key_of_table",
    "note_l2_first_class",
    "note_schema_class",
    "note_tenancy_class",
    "restore_collection_classes",
    "schema_of_table",
    "has_write_generation",
    "written_l2_first",
    "source_reads",
    "split_generation_token",
    "table_named_by_class",
    "tables_with_write_generation",
    "tenancy_of_table",
    "vouched_generation",
]


@runtime_checkable
class GenerationSource(Protocol):
    """reads and advances each table's write generation.

    A source that can advance and not read declares ``reads_generations = False``
    (:data:`READS_GENERATIONS_ATTRIBUTE`, read through :func:`source_reads`); absence caching is
    then off on its registry.
    """

    async def current(self, table_name: str) -> str:
        """the table's current generation, as an opaque token compared for equality only.

        MUST change whenever :meth:`advance` has run for the table since the token was read, and
        MUST also change when the store holding the generation was replaced -- a reset counter
        that returned to an old value would revalidate every absence recorded before it.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token
        :rtype: str
        :raises GenerationUnavailableError: when the generation cannot be read
        """
        ...

    async def advance(self, table_name: str) -> str | None:
        """move the table's generation on, after a write to it has committed, and say what it became.

        The token returned is the one this advance wrote, never a later one: the caller stamps it
        on the row broadcasts of the commit it advanced for, and a follower counts those rows
        against exactly that advance. A source whose tokens are ``{incarnation}:{count}``
        (:func:`split_generation_token`) can be followed; any other token only ever compares
        unequal, so a follower is behind on the table whenever it moves.

        :param table_name: the collection's table
        :ptype table_name: str
        :return: the generation token this advance wrote, or ``None`` when the source knows that
            nothing was advanced (a pod whose broker advances no generation yet); the write's rows
            then name no generation
        :rtype: str | None
        :raises GenerationUnavailableError: when the generation cannot be advanced
        """
        ...


@runtime_checkable
class _VouchedGenerationSource(Protocol):
    """a source over a log with a retention, which can say a position the log vouches for, not only compare.

    :class:`threetears.epoch.EpochGenerationSource` and a :class:`~threetears.core.backends.BrokerGenerationSource`
    over an epoch reader are; read through :func:`vouched_generation`.
    """

    async def current_vouched(self, table_name: str) -> str:
        """the table's generation as a position its log vouches for: its newest epoch's, or, when the log holds none
        of the table (never written, or every epoch aged out), the log's newest sequence. What a full, or a copy's
        cold-start mark, is stamped at, its rows read after.

        :param table_name: the table
        :ptype table_name: str
        :return: the generation token
        :rtype: str
        :raises GenerationUnavailableError: when the generation cannot be read
        """
        ...


async def vouched_generation(source: GenerationSource, table_name: str) -> str:
    """the token a writer stamps a full it rebuilds or recovers at, read BEFORE the rows: a position the log vouches
    for (:meth:`_VouchedGenerationSource.current_vouched`).

    WHY (2026-11-28): :meth:`GenerationSource.current` is a compare-only token, ``:0`` for a table whose every epoch
    aged out of the epoch log's 24 h retention. A full stamped there was judged ``aged_out`` by every copy loading it,
    which then waited for ever for a recovered full (``threetears.epoch.generation``'s ``read_vouched``). A source with
    no such method keeps no log with a retention (a counter, a test's double): its current token is its vouched one.

    :param source: the writer's generation source
    :ptype source: GenerationSource
    :param table_name: the table
    :ptype table_name: str
    :return: the generation token
    :rtype: str
    :raises GenerationUnavailableError: when the generation cannot be read
    """
    if isinstance(source, _VouchedGenerationSource):
        return await source.current_vouched(table_name)
    return await source.current(table_name)


async def announce_unheard_writes(
    source: GenerationSource,
    tables: Iterable[str],
    *,
    schema: str | None = None,
    tenancy: Tenancy | Mapping[str, Tenancy] | None = None,
) -> dict[str, str]:
    """advance each table once for writes that no collection made and no row broadcast names.

    For a writer that changes rows it cannot list -- a schema migration, a restore, a bulk repair
    in SQL. Nothing is published for the advance, so every process following a table finds a count
    it did not hear and applies its change record, which names the whole table: the reach is unknown,
    so every row of the table, and everything derived from it, is the change. Call it after the writes
    have committed, never before: a follower that applied it first would re-read the old rows.

    The record is a reset (:data:`~threetears.core.collections.epoch_change.RESET_REASON`), the whole-table form every
    follower of 0.95.0 on reads as that table's cold start: a copy reads it again from L3 once (one that loads the
    table from the volume waits for its writer's full, which the writer rebuilds from L3), and a registry drops it.
    WHY (Pace, 2026-12-02): the whole-table record naming no reach was the form of writers older than 0.95.0, whose
    read path (``legacy_whole_record``) is deleted in 0.98.0; this was its last writer. No reset marker is written: a
    marker says the table was emptied (``run_markers.record_table_reset``), and a migration's table keeps its rows.

    Every table is attempted even when one fails, and the failures are raised together after,
    because a table left unadvanced keeps every follower's stale rows with nothing to correct them.

    :param source: the source the writer's process advances through
    :ptype source: GenerationSource
    :param tables: the tables written; each is advanced once
    :ptype tables: Iterable[str]
    :param schema: the schema the writes ran in: an agent-schema table's record goes under it
        (:func:`advance_for_write`); ``None`` for a platform writer, which an agent-schema table refuses
    :ptype schema: str | None
    :param tenancy: the tenancy a table no class defined here declares is keyed by: one for every such table, or one
        by table name (a table the mapping does not name keeps today's fallback). A class's declaration always wins.
        WHY: a writer that rewrites a table no imported class declares (a provider's table in an agent schema) knows
        it is ``TENANT_BY_SCHEMA``; without it the record goes on ``_all``, where none of the table's pods read it.
        ``None`` keys every table by its declaration, as before
    :ptype tenancy: Tenancy | Mapping[str, Tenancy] | None
    :return: each table's token, as :meth:`GenerationSource.advance` returned it
    :rtype: dict[str, str]
    :raises GenerationUnavailableError: when any table could not be advanced, or its advance returned
        no generation, naming each
    """
    tokens: dict[str, str] = {}
    failed: dict[str, str] = {}
    for table in sorted(set(tables)):
        try:
            # a write nobody listed the rows of: its reach is the table, recorded as a reset (docstring)
            token = await advance_for_write(
                source, table, None, schema=schema, reason=RESET_REASON, tenancy=_announced_tenancy(table, tenancy)
            )
        except GenerationUnavailableError as exc:
            failed[table] = str(exc)
            continue
        if not isinstance(token, str) or not token:
            # a source that does not say what it wrote may have moved nothing, and an announcement
            # that reached no follower leaves every one serving the old rows: a failure
            failed[table] = f"the source advanced {table} without returning a generation"
            continue
        tokens[table] = token
    if failed:
        raise GenerationUnavailableError(
            "writes no collection announced could not be put on the epoch system; followers keep what "
            f"they hold of these tables until each moves again: {failed}"
        )
    return tokens


def _announced_tenancy(table: str, given: Tenancy | Mapping[str, Tenancy] | None) -> Tenancy | None:
    """the tenancy :func:`announce_unheard_writes` keys ``table``'s record by: its class's declaration, else the one
    given for it.

    :param table: the table
    :ptype table: str
    :param given: the announcer's tenancy, for every table or by table
    :ptype given: Tenancy | Mapping[str, Tenancy] | None
    :return: the tenancy to key by; ``None`` for :func:`advance_for_write` to look the table up as it always does
    :rtype: Tenancy | None
    """
    if given is None:
        return None
    declared = _declared_tenancy(table)
    if declared is not None:
        return declared
    return given if isinstance(given, Tenancy) else given.get(table)


#: the optional attribute a :class:`GenerationSource` sets to ``False`` when it can advance a table's
#: generation and cannot read one, so :meth:`GenerationSource.current` always raises. A source
#: without the attribute reads.
READS_GENERATIONS_ATTRIBUTE: Final = "reads_generations"


def source_reads(source: GenerationSource | None) -> bool:
    """whether ``source`` can read a table's generation, not only advance it.

    Reading and advancing are separate capabilities. A pod's
    :class:`~threetears.core.backends.BrokerGenerationSource` advances through the L3 broker and
    may hold no reader, and a collection that caches absences needs a generation it can READ to
    stamp them with: on a source that cannot, it caches none, exactly as with no source at all.

    :param source: the registry's source, or ``None``
    :ptype source: GenerationSource | None
    :return: ``True`` when there is a source and it does not say it cannot read
    :rtype: bool
    """
    return source is not None and bool(getattr(source, READS_GENERATIONS_ATTRIBUTE, True))


class WriteGeneration:
    """the type of :data:`WRITE_GENERATION`: every committed write to the table advances its generation."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "WRITE_GENERATION"


class L2WriteGeneration:
    """the type of :data:`L2_WRITE_GENERATION`: a table kept in L2 alone, whose generation is kept there too.

    A table no L3 commit writes has no broker to advance its generation, and a pod may not write the
    epoch bucket. Its writes are compare-and-sets on the owner's own L2 keys, so its generation is one
    more key beside them (``{scope}.{table}-generation``, under the same grant), advanced by every
    write that changes a row -- each won compare-and-set, delete and eviction -- and followed by every
    registry holding the collection (:meth:`CollectionRegistry.catch_up_l2_generations`). Tokens are
    ``{incarnation}:{count}``: the incarnation is minted when the key is first written, so a wiped
    bucket starts another and every follower is behind on the table until its epochs are restored.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "L2_WRITE_GENERATION"


@dataclass(frozen=True, slots=True)
class NoWriteGeneration:
    """a collection's declared decision that writes to its table advance no generation.

    For a table that shares a cache across pods and is written too often for an advance per
    commit to be worth it. Nothing can then tell a pod that its cache of the table is behind, so
    the reason is part of the declaration and is never empty.

    :ivar reason: why this table carries no write generation
    """

    reason: str

    def __post_init__(self) -> None:
        """refuse a declaration that gives no reason.

        :return: nothing
        :rtype: None
        :raises ValueError: when ``reason`` is empty or only whitespace
        """
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("NoWriteGeneration needs a reason: say why this table carries no write generation")


class UndeclaredWriteGeneration:
    """the type of :data:`WRITE_GENERATION_UNDECLARED`: the collection has not been switched on.

    What :attr:`BaseCollection.write_generation` is until a class says otherwise, in the releases
    where carrying a write generation is something a table is switched on to do. Such a collection
    behaves exactly as it did before write generations were followed: it advances one only where
    absence caching already made it. Switching a table on is declaring
    ``write_generation = WRITE_GENERATION`` on its collection class; making every collection carry
    one unless it declares :class:`NoWriteGeneration` is changing that one default.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "WRITE_GENERATION_UNDECLARED"


#: declare on a collection class to switch its table on: every committed write advances the
#: table's write generation, once per commit, and every row broadcast of that commit names it.
WRITE_GENERATION: Final = WriteGeneration()

#: declare on a collection class kept in L2 alone to keep its write generation in L2 beside its rows
#: (:class:`L2WriteGeneration`), with each advance's change record beside it, so a replica that missed
#: a row broadcast evicts exactly that row at the next catch-up pass.
L2_WRITE_GENERATION: Final = L2WriteGeneration()

#: the default: the collection has declared nothing, and writes as it did before. See
#: :class:`UndeclaredWriteGeneration`.
WRITE_GENERATION_UNDECLARED: Final = UndeclaredWriteGeneration()

#: everything :attr:`BaseCollection.write_generation` may hold.
WriteGenerationDeclaration = WriteGeneration | L2WriteGeneration | NoWriteGeneration | UndeclaredWriteGeneration


class GenerationVerdict(StrEnum):
    """what a pod learns when it compares a table's generation with its own mark.

    :cvar CURRENT: every advance up to the generation was accounted for; nothing to do
    :cvar FIRST_SIGHT: the pod had no mark for the table, so it cannot vouch for what it cached
        before it started following
    :cvar REPLACED: the generation belongs to another incarnation of its store than the mark's, so
        counts cannot be compared and any number of writes may have been missed
    :cvar MISSED: same incarnation, and an advance the pod did not hear every row of
    """

    CURRENT = "current"
    FIRST_SIGHT = "first_sight"
    REPLACED = "replaced"
    MISSED = "missed"


#: how many advances one table's mark remembers as heard but not yet contiguous with the mark. A
#: follower nobody runs a pass for would otherwise remember every advance after the first one it
#: missed, for ever. Past this the mark stops recording, which a pass reads as an advance unheard.
_MAX_REMEMBERED_ADVANCES: Final = 4096


@dataclass(frozen=True, slots=True)
class _Heard:
    """the rows a pod has heard of one advance.

    :ivar rows: how many row broadcasts of the advance have arrived
    :ivar of: how many rows the advance covered, as its broadcasts state
    :ivar data: the advance is a record a reader sees; False for quiet-time cleanup's own (:meth:`GenerationMarks.
        passed`), which moves the walk's mark and never where the data stands (:meth:`GenerationMarks.held`)
    """

    rows: int
    of: int
    data: bool = True


@dataclass(frozen=True, slots=True)
class _TableMark:
    """one followed table's mark.

    :ivar sighted: whether a generation has ever been recorded for the table
    :ivar incarnation: the incarnation of the recorded generation; ``None`` when the store held no
        generation for the table at all
    :ivar accounted: every advance up to and including this count, under :attr:`incarnation`, is
        accounted for
    :ivar heard: advances beyond :attr:`accounted` this pod has heard rows of, by
        ``(incarnation, count)``; a :func:`~threetears.core.frozen_state.hashed_map` (a persistent hash trie), so a
        count (one advance set) makes anew only its key's leaf and path, never every waiting advance a count, and
        the map stores only the advances still waiting (the logged map before it kept every 4,096 changes as a chunk
        for ever; 20,000 advances heard and passed took 237 ms CPU on it, 150 on this, 249 on a sorted map,
        2026-12-03). Replaced whole by
        :func:`~dataclasses.replace` and a frozen ``dict`` copied each count, hearing W waiting advances cost O(W^2):
        20,000 advances heard behind one gap held one turn 0.52 s, and counting each one's last rows 0.88 s more
        (``_MAX_REMEMBERED_ADVANCES`` waiting; macOS arm64, Python 3.14, 2026-11-25)
    :ivar overflowed: whether :attr:`heard` stopped recording because it was full
    :ivar held: the count of the table's own newest record at or below :attr:`accounted` (where the data held stands,
        :meth:`GenerationMarks.held`); ``None`` while not known, read as :attr:`accounted` itself
    :ivar held_known: whether :attr:`held` is a record this pod applied, heard or read as the table's newest; False for
        a floor it adopted (a full's, a checkpoint's) and kept across a quiet move, which a read of the table's newest
        epoch at or below the mark replaces (:meth:`GenerationMarks.saw_newest`)
    :ivar spans: the stretches ``(held, through)`` the mark has stood in, oldest first, at most
        :data:`_MAX_HELD_SPANS`: in each, ``held`` is the table's newest record at or before every count up to
        ``through``. Facts of the log, true for good, so a mark a copy's older change recorded is read at its data too
        (:meth:`GenerationMarks.held_at`)
    :ivar withheld_from: the count of a full's floor adopted with no data mark (:meth:`GenerationMarks.adopt_full`):
        while :attr:`held_known` is False, where the data stands at or past it is withheld from consumers (None), never
        the floor; None when nothing is withheld
    """

    sighted: bool = False
    incarnation: str | None = None
    accounted: int = 0
    heard: Mapping[tuple[str, int], _Heard] = field(default_factory=hashed_map)
    overflowed: bool = False
    held: int | None = None
    held_known: bool = False
    spans: tuple[tuple[int, int], ...] = ()
    withheld_from: int | None = None


def _withheld(mark: _TableMark, count: int) -> bool:
    """whether where the data stands at ``count`` is withheld: a full's floor adopted with no data mark, nothing known
    of the data since (:attr:`_TableMark.withheld_from`).

    :param mark: the table's mark
    :ptype mark: _TableMark
    :param count: a count of the mark's incarnation
    :ptype count: int
    :return: whether it is withheld
    :rtype: bool
    """
    return mark.withheld_from is not None and not mark.held_known and count >= mark.withheld_from


#: how many stretches one table's mark remembers (:attr:`_TableMark.spans`): one is added only when the table's newest
#: record moved and a quiet move follows it, so a few cover every change a copy keeps a stamp of; a mark older than
#: every one kept is read as itself, as every mark was before marks followed the data (2026-12-15)
_MAX_HELD_SPANS: Final = 64


def _spanned(mark: _TableMark) -> _TableMark:
    """``mark`` with the stretch it stands in now, ``(held, accounted)``, remembered: the last stretch widened when it
    is of the same record, else a new one (the oldest let go past :data:`_MAX_HELD_SPANS`). Nothing to remember while
    the mark is its own data (held unknown, or at the mark).

    :param mark: the table's mark
    :ptype mark: _TableMark
    :return: the mark, its stretches brought up to date
    :rtype: _TableMark
    """
    held = mark.held
    if held is None or held >= mark.accounted:
        return mark
    spans = mark.spans
    if spans and spans[-1][0] == held:
        if spans[-1][1] >= mark.accounted:
            return mark
        spans = (*spans[:-1], (held, mark.accounted))
    else:
        spans = (*spans, (held, mark.accounted))[-_MAX_HELD_SPANS:]
    return replace(mark, spans=spans)


class GenerationMarks:
    """per followed table, the last write generation whose writes this pod has accounted for.

    One per :class:`~threetears.core.collections.registry.CollectionRegistry`. Nothing here does
    I/O, awaits or drops anything: the registry feeds it every row broadcast that names a
    generation (:meth:`hear`) and every advance its own writes made (:meth:`account`), and a
    catch-up pass asks it to judge the generation it just read (:meth:`judge`). A table nobody
    asked to follow costs nothing: its broadcasts are not recorded.
    """

    __slots__ = ("_tables",)

    def __init__(self) -> None:
        """start following nothing.

        :return: nothing
        :rtype: None
        """
        #: an immutable value replaced whole on change, as each table's mark is
        self._tables: Mapping[str, _TableMark] = frozen()

    def follow(self, table_name: str) -> None:
        """start keeping a mark for ``table_name``; a no-op when one is already kept.

        :param table_name: the table to follow
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        if table_name not in self._tables:
            self._tables = with_entry(self._tables, table_name, _TableMark())

    def unfollow(self, table_name: str) -> None:
        """stop keeping a mark for ``table_name``.

        :param table_name: the table to stop following
        :ptype table_name: str
        :return: nothing
        :rtype: None
        """
        self._tables = without_entry(self._tables, table_name)

    def waiting_advances(self) -> int:
        """the advances heard past each table's accounted mark and still waiting (:attr:`_TableMark.heard`), summed: a
        count of small entries (bounded a table by ``_MAX_REMEMBERED_ADVANCES``), for the process's memory report.
        Read on any thread: each table's mark is replaced whole.

        :return: the count
        :rtype: int
        """
        return sum(len(mark.heard) for mark in self._tables.values())

    def follows(self, table_name: str) -> bool:
        """whether a mark is kept for ``table_name``.

        :param table_name: the table
        :ptype table_name: str
        :return: ``True`` when the table is followed
        :rtype: bool
        """
        return table_name in self._tables

    @property
    def followed(self) -> tuple[str, ...]:
        """every followed table, in the order each was first followed.

        :return: the table names
        :rtype: tuple[str, ...]
        """
        return tuple(self._tables)

    def recorded(self, table_name: str) -> str | None:
        """the generation recorded for ``table_name``, as a token, for a log line or an assertion.

        :param table_name: the table
        :ptype table_name: str
        :return: ``{incarnation}:{accounted}``, or ``None`` when the table is not followed, has no
            mark yet, or its store held no generation when the mark was taken
        :rtype: str | None
        """
        mark = self._tables.get(table_name)
        if mark is None or not mark.sighted or mark.incarnation is None:
            return None
        return f"{mark.incarnation}:{mark.accounted}"

    def held(self, table_name: str) -> str | None:
        """where the data this pod holds of ``table_name`` stands: the token of the table's own newest record at or
        before :meth:`recorded`. The mark a consumer compares (a copy's ``marks()``, a pin's marks), never the walk's.

        **Why** (owner's ruling 2026-12-15; cobalt dev 2026-12-15, two replicas at identical data held 951388 and
        951416 for the same tables): :meth:`recorded` is where this pod's walk of the log stands, and a quiet move
        (:meth:`vouch`) takes it to the log's head, a position other tables' records move, at whatever moment this
        pod's pass ran. Two copies holding the same rows held different marks, and every consumer comparing them by
        token (a cut's listing against a copy's position) read identical data as different until the next commit.
        The table's newest record at or before the mark is the same on every copy holding the same rows, and moves
        only with a record of the table.

        **Why every reader stays right.** Nothing of the table lies between this and :meth:`recorded` (each move
        past it either applied a record, which becomes this, or was vouched by the log as holding none of the table),
        so "the copy holds every change of the table up to token T" reads the same against either, for every T that
        is a DATA record of the table: a cut's listing, a noted commit, a takeover head read as the table's newest
        data record (``LogHead.current_data``). Not for a quiet-time cleanup record: it only vouches, so this never
        moves to it, and a head that is the table's newest record of any kind can sit past this for ever on a quiet
        table (prod 2026-12-19: a takeover judged every state behind for 8 hours; the fold's run-27 precedent,
        ``newest_data_epochs``).

        :param table_name: the table
        :ptype table_name: str
        :return: ``{incarnation}:{count}``; :meth:`recorded` while the table's newest record is not known (a floor
            adopted with the table's records gone from the log); ``None`` as :meth:`recorded`, and while a full's floor
            adopted with no data mark is all that is known (:meth:`adopt_full`)
        :rtype: str | None
        """
        mark = self._tables.get(table_name)
        if mark is None or not mark.sighted or mark.incarnation is None or _withheld(mark, mark.accounted):
            return None
        return f"{mark.incarnation}:{mark.accounted if mark.held is None else mark.held}"

    def held_at(self, table_name: str, token: str | None) -> str | None:
        """:meth:`held` for a mark this pod recorded before: the table's newest record at or before ``token``, from the
        stretch the mark stood in (:attr:`_TableMark.spans`). A copy pins each change with the marks of its walk
        (``CopyFollower.current``), some older than :meth:`recorded`; read through here, each is at its data.

        :param table_name: the table
        :ptype table_name: str
        :param token: a mark :meth:`recorded` answered, now or before
        :ptype token: str | None
        :return: the record's token; ``token`` itself when no stretch kept holds it (a record itself, another
            incarnation's, or older than every stretch kept); None at or past a full's floor adopted with no data mark
            while nothing is known of the data (:meth:`adopt_full`)
        :rtype: str | None
        """
        mark = self._tables.get(table_name)
        parts = None if token is None else split_generation_token(token)
        if mark is None or parts is None or parts[0] != mark.incarnation:
            return token
        count = parts[1]
        if _withheld(mark, count):
            return None
        if mark.held is not None and mark.held <= count <= mark.accounted:
            return f"{mark.incarnation}:{mark.held}"
        for held, through in reversed(mark.spans):
            if held <= count <= through:
                return f"{mark.incarnation}:{held}"
        return token

    def withheld(self, table_name: str) -> bool:
        """whether :meth:`held` answers None because where the data stands is withheld (a full's floor adopted with no
        data mark, nothing known of the data since: :meth:`adopt_full`), never because the table has no mark at all.

        **Why** (owner-approved, cobalt dev 2026-12-16): a consumer reading None cannot tell "wait, the data's mark is
        not known yet" from "the copy holds no change of this table". A reports set pass would read a withheld table as
        the second, record the set's position without it, and its cuts' listings would then lack the table (whole
        rewrites); before marks were withheld, a pass right after a cold start recorded the quiet head :1050283 as the
        position of demographic_analysis and race_detail, every cut pinned the data's :945032 below it, 306 refused. A
        consumer that names withheld tables waits for them instead: late, never wrong.

        :param table_name: the table
        :ptype table_name: str
        :return: whether its mark is withheld now; False for a table not followed or with no mark
        :rtype: bool
        """
        mark = self._tables.get(table_name)
        return mark is not None and mark.sighted and mark.incarnation is not None and _withheld(mark, mark.accounted)

    def withheld_at(self, table_name: str, token: str | None) -> bool:
        """:meth:`withheld` for a mark this pod recorded before: whether :meth:`held_at` answers None for ``token``
        because where the data stands there is withheld, never because the token is None (no mark).

        :param table_name: the table
        :ptype table_name: str
        :param token: a mark :meth:`recorded` answered, now or before
        :ptype token: str | None
        :return: whether it is withheld
        :rtype: bool
        """
        mark = self._tables.get(table_name)
        parts = None if token is None else split_generation_token(token)
        if mark is None or parts is None or parts[0] != mark.incarnation:
            return False
        return _withheld(mark, parts[1])

    def saw_newest(self, table_name: str, token: str | None) -> None:
        """take ``token``, the table's newest epoch just read, as where the data stands, when it is at or below the
        mark: every record of the table up to the mark is accounted for, and none lies after ``token``. For a mark
        whose data is not known (a floor adopted, :attr:`_TableMark.held_known`), and to raise a known one; never
        lowered below a record known (a read made before a later record was applied is older than it).

        No read: the catch-up reads the table's newest epoch already, to judge the mark against it.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the table's newest epoch as read (``GenerationSource.current``), or None
        :ptype token: str | None
        :return: nothing
        :rtype: None
        """
        mark = self._tables.get(table_name)
        parts = None if token is None else split_generation_token(token)
        if mark is None or parts is None or not mark.sighted or parts[0] != mark.incarnation:
            return
        count = parts[1]
        if count > mark.accounted:
            return
        if count <= 0:
            # ":0" names no record (the table's every record left the log): nothing is learned of the data, and a
            # full's floor withheld (adopt_full) is let go: the read the withhold waited for has run, and says no record
            # of the table lies at or below the mark, so the mark stands as every mark did before data marks
            if mark.withheld_from is not None:
                self._tables = with_entry(self._tables, table_name, replace(mark, withheld_from=None))
            return
        if mark.held_known and mark.held is not None and count <= mark.held:
            return
        self._tables = with_entry(
            self._tables, table_name, _spanned(replace(mark, held=count, held_known=True, withheld_from=None))
        )

    def highest_heard(self, table_name: str) -> str | None:
        """the newest generation this pod has heard any row of or accounted for, as a token.

        At or past :meth:`recorded`: an advance still waiting on a gap has had rows applied here. A
        cache that starts trusting a table part-way through takes this as its floor, since rows up
        to it were applied before it could hear them.

        :param table_name: the table
        :ptype table_name: str
        :return: ``{incarnation}:{count}``, or ``None`` when :meth:`recorded` is
        :rtype: str | None
        """
        mark = self._tables.get(table_name)
        if mark is None or not mark.sighted or mark.incarnation is None:
            return None
        newest = max(
            (count for incarnation, count in mark.heard if incarnation == mark.incarnation),
            default=mark.accounted,
        )
        return f"{mark.incarnation}:{max(newest, mark.accounted)}"

    def adopt(self, table_name: str, source: GenerationMarks) -> None:
        """take ``source``'s mark for ``table_name`` as this one's, and follow the table.

        For a second set of marks fed the same broadcasts from some point on (a cache counting what
        it has itself been told): adopting at that point makes the two agree on everything heard
        before it.

        :param table_name: the table
        :ptype table_name: str
        :param source: the marks to copy from
        :ptype source: GenerationMarks
        :return: nothing
        :rtype: None
        """
        theirs = source._tables.get(table_name)
        # a mark is immutable, so theirs is taken as it is: neither registry's later change reaches the other
        self._tables = with_entry(self._tables, table_name, _TableMark() if theirs is None else theirs)

    def pending(self, table_name: str) -> tuple[str, ...]:
        """the advances beyond the mark this pod has heard rows of but cannot yet count, as tokens, for a log line.

        An advance waits here while one before it is unheard: the mark moves past an advance only once every one
        before it is accounted for.

        :param table_name: the followed table
        :ptype table_name: str
        :return: each waiting advance as ``incarnation:count (rows heard/rows)``, in count order; empty when the
            table is not followed or nothing waits
        :rtype: tuple[str, ...]
        """
        mark = self._tables.get(table_name)
        if mark is None:
            return ()
        return tuple(
            f"{incarnation}:{count} ({heard.rows}/{heard.of})"
            for (incarnation, count), heard in sorted(mark.heard.items(), key=lambda item: item[0][1])
        )

    def hear(self, table_name: str, token: str, bump_rows: int, *, rows: int = 1) -> None:
        """record row broadcasts of the advance that wrote ``token``: one, or a batched message's ``rows``.

        :param table_name: the table the rows belong to
        :ptype table_name: str
        :param token: the generation the rows' commit advanced to
        :ptype token: str
        :param bump_rows: how many rows that advance covered
        :ptype bump_rows: int
        :param rows: how many of its rows were heard
        :ptype rows: int
        :return: nothing
        :rtype: None
        """
        self._record(table_name, token, rows=rows, of=bump_rows)

    def account(self, table_name: str, token: str) -> None:
        """record an advance this pod made itself: it needs no broadcast to know every row of it.

        :param table_name: the table advanced
        :ptype table_name: str
        :param token: the generation the advance wrote
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._record(table_name, token, rows=1, of=1)

    def heard_in_full(self, table_name: str, token: str) -> bool:
        """whether every row of the advance that wrote ``token`` was heard or applied here.

        A follower walking a table's epochs skips applying one it heard in full: its broadcasts evicted
        every row already.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the advance
        :ptype token: str
        :return: ``True`` when it was heard in full, or is at or below the mark
        :rtype: bool
        """
        mark = self._tables.get(table_name)
        parts = split_generation_token(token)
        if mark is None or parts is None or not mark.sighted:
            return False
        if parts[0] == mark.incarnation and parts[1] <= mark.accounted:
            return True
        heard = mark.heard.get(parts)
        return heard is not None and heard.rows >= heard.of and not mark.overflowed

    def advance_to(self, table_name: str, token: str) -> None:
        """move the mark to ``token``, a record of the table: every advance of the table up to it is accounted for,
        and the data held stands at it (:meth:`held`).

        For a follower that walked the table's epochs up to ``token`` and applied, or heard in full,
        every one. A mark taken over no generation takes ``token``'s incarnation. Advances heard beyond
        ``token`` stay. A move to a position that is not the table's record (the log's head, a list's vouched
        reach) is :meth:`vouch`.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the generation accounted up to: the table's record (its newest as read, or one walked)
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._moved_to(table_name, token, record=True)

    def vouch(self, table_name: str, token: str) -> None:
        """move the mark to ``token``, a position the log vouches holds nothing of the table after the mark (a quiet
        move to the log's head; the durable list's reach): every advance of the table up to it is accounted for, and
        the data held stays where it stood (:meth:`held`), or at the newest record heard and passed by the move.

        **Why apart from** :meth:`advance_to` (owner's ruling 2026-12-15): the mark still moves, so a quiet table's
        walk stays inside the log's retention (``quiet_marks_tick``); what the data stands at must not, since a head is
        where this pod's pass happened to read the log, and two copies of the same rows then held different marks.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the position vouched through
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._moved_to(table_name, token, record=False)

    def _moved_to(self, table_name: str, token: str, *, record: bool) -> None:
        """:meth:`advance_to` (``record``) or :meth:`vouch`.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the generation accounted up to
        :ptype token: str
        :param record: whether ``token`` is the table's record
        :ptype record: bool
        :return: nothing
        :rtype: None
        """
        mark = self._tables.get(table_name)
        parts = split_generation_token(token)
        if mark is None or parts is None or not mark.sighted:
            return
        if mark.incarnation is None:
            mark = replace(mark, incarnation=parts[0], accounted=0, held=None, held_known=False, spans=())
            self._tables = with_entry(self._tables, table_name, mark)
        if parts[0] != mark.incarnation or parts[1] <= mark.accounted:
            return
        incarnation = mark.incarnation
        held, known = mark.held, mark.held_known
        if record:
            held, known = parts[1], True
        else:
            # every advance heard and passed by the move is the table's record: the newest of them is the data's
            passed = max(
                (
                    key[1]
                    for key, heard in mark.heard.items()
                    if key[0] == incarnation and key[1] <= parts[1] and heard.data
                ),
                default=None,
            )
            if passed is not None:
                held, known = passed, True
            elif held is None and mark.accounted > 0:
                # the mark was its own data (a floor adopted, or a record): it stays there; a mark at ":0" names no
                # record, and moves as the walk does (the table's newest is learned once read, saw_newest)
                held = mark.accounted
        mark = replace(
            mark,
            accounted=parts[1],
            overflowed=False,
            heard=hashed_map(
                {key: heard for key, heard in mark.heard.items() if key[0] == incarnation and key[1] > parts[1]}
            ),
            held=held,
            held_known=known,
        )
        self._tables = with_entry(self._tables, table_name, _spanned(mark))

    def passed(self, table_name: str, token: str) -> None:
        """record that the advance that wrote ``token`` is quiet-time cleanup's own record, applied as such: the walk's
        mark moves past it as :meth:`applied` moves it, and where the data stands (:meth:`held`) does not.

        **Why** (owner's ruling 2026-12-15, run 27 of ``diagnosis-rebuilt-cuts-token-drift``): a cleanup record
        removes only rows stamped below its floor, which no reader sees, so it changes nothing a reader sees. Taken as
        the data's mark, two copies of identical rows held different marks by when each last walked a cleanup record
        (952022 against 962963, cobalt dev), and with cleanup running every 0.1 s that was nearly always.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the cleanup record's advance
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._applied(table_name, token, data=False)

    def applied(self, table_name: str, token: str) -> None:
        """record that the change of the advance that wrote ``token`` was fetched and applied in full.

        Once every advance up to the generation read is applied or heard, the mark has moved to it
        and an overflow (which hid which advances were heard) is spent.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the advance applied
        :ptype token: str
        :return: nothing
        :rtype: None
        """
        self._applied(table_name, token, data=True)

    def _applied(self, table_name: str, token: str, *, data: bool) -> None:
        """:meth:`applied` (``data``) or :meth:`passed`.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the advance applied
        :ptype token: str
        :param data: whether it is a record a reader sees
        :ptype data: bool
        :return: nothing
        :rtype: None
        """
        mark = self._tables.get(table_name)
        parts = split_generation_token(token)
        if mark is not None and parts is not None and mark.sighted and mark.incarnation is None:
            mark = replace(mark, incarnation=parts[0], accounted=0, held=None, held_known=False, spans=())
            self._tables = with_entry(self._tables, table_name, mark)
        if mark is None or parts is None or not mark.sighted or parts[0] != mark.incarnation:
            return
        if parts[1] > mark.accounted:
            mark = self._moved_on(replace(mark, heard=with_entry(mark.heard, parts, _Heard(rows=1, of=1, data=data))))
        if mark.overflowed and not any(heard.rows < heard.of for heard in mark.heard.values()):
            # the overflow only hid which advances were heard; every one up to here is applied now
            mark = replace(mark, overflowed=False)
        self._tables = with_entry(self._tables, table_name, mark)

    def continue_under(self, table_name: str, lost: str, restored: str, covered_from: int | None) -> bool:
        """carry the table's mark from a lost log's incarnation to the start of the one restored from it.

        A restore puts back, under ``restored``, what the L3 change notes say changed after ``covered_from``
        of the lost log, in no particular order. A mark under ``lost`` at or past ``covered_from`` missed
        only epochs the notes cover, so it is carried to the restored log's start, with nothing heard: the
        follower walks every restored record and applies each, which evicts some rows it already held
        current, never fewer than it missed. An older mark, or a restore whose notes cover nothing, is left
        as it is.

        :param table_name: the followed table
        :ptype table_name: str
        :param lost: the lost log's incarnation
        :ptype lost: str
        :param restored: the restored log's incarnation
        :ptype restored: str
        :param covered_from: the lost log's sequence from which the notes cover every epoch; ``None`` when
            they cover none
        :ptype covered_from: int | None
        :return: whether the mark was carried over
        :rtype: bool
        """
        mark = self._tables.get(table_name)
        if (
            mark is None
            or not mark.sighted
            or mark.incarnation != lost
            or covered_from is None
            or mark.accounted < covered_from
        ):
            return False
        self._tables = with_entry(
            self._tables,
            table_name,
            replace(
                mark,
                incarnation=restored,
                accounted=0,
                heard=hashed_map(),
                overflowed=False,
                held=None,
                held_known=False,
                spans=(),
                # a floor withheld stays withheld under the restored log, from its start; one already known is not
                withheld_from=0 if _withheld(mark, mark.accounted) else None,
            ),
        )
        return True

    def adopt_generation(self, table_name: str, token: str | None) -> None:
        """take ``token`` as the table's mark, for a follower that holds nothing older than it.

        A pod starts following before it serves the table, so at its first sight of the generation
        everything it holds was read at or after it: there is nothing to catch up. Advances heard
        beyond ``token`` stay, since their broadcasts outran the read.

        Where the data stands is not known from ``token`` alone (a full's or a checkpoint's floor may be a position
        the log vouched, not a record): it is the mark itself until the next read of the table's newest epoch at or
        below it says (:meth:`saw_newest`). The stretches kept of the same log stay: they are facts of it.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the generation read, or ``None`` when the store holds none
        :ptype token: str | None
        :return: nothing
        :rtype: None
        :raises KeyError: when ``table_name`` is not followed
        """
        self._adopt(table_name, token, None, withhold=False)

    def adopt_full(self, table_name: str, token: str | None, data: str | None) -> None:
        """:meth:`adopt_generation` for a full's floor a copy loaded, with the table's newest data record at or before
        it as the full's writer recorded it (``FullTable.data_at``): where the data stands is known from the first
        moment. With none (a manifest an older writer published, or a floor no data mark is kept for), where the data
        stands is withheld (:meth:`held` and :meth:`held_at` answer None) until it is known: the next read of the
        table's newest epoch (:meth:`saw_newest`), or a record of the table applied.

        **Why** (cobalt dev 2026-12-16): the writer's quiet pass moves a quiet table's full to the log's head by the
        manifest alone, so a full's floor is often no record of the table. A reports pod cold-started from such a full
        handed out the floor (:1050283) as its data mark until its first catch-up read the table's newest data record
        (:945032); a file-set pass between recorded the floor as the set's position, and every later cut pinned
        :945032, below it, and was refused (``FullBelowSetError``): 306 refusals, the set stuck, old files served. The
        floor is never handed out as the data's mark: late (withheld) is survivable, a mark past the data is not.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the full's floor (``full_table_floor``), or ``None`` when its store holds none
        :ptype token: str | None
        :param data: the table's newest data record at or before ``token``, as the full carries it; None when it
            carries none. One of another incarnation, past ``token`` or naming no record is taken as none
        :ptype data: str | None
        :return: nothing
        :rtype: None
        :raises KeyError: when ``table_name`` is not followed
        """
        self._adopt(table_name, token, data, withhold=True)

    def _adopt(self, table_name: str, token: str | None, data: str | None, *, withhold: bool) -> None:
        """:meth:`adopt_generation` (no data, nothing withheld) or :meth:`adopt_full`.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the generation adopted, or ``None``
        :ptype token: str | None
        :param data: where the data stands at or before ``token``, when known
        :ptype data: str | None
        :param withhold: whether where the data stands is withheld while ``data`` says nothing
        :ptype withhold: bool
        :return: nothing
        :rtype: None
        :raises KeyError: when ``table_name`` is not followed
        """
        mark = self._tables[table_name]
        incarnation, count = self._parts(token)
        said = None if data is None else split_generation_token(data)
        held: int | None = None
        withheld: int | None = None
        if said is not None and said[0] == incarnation and 0 < said[1] <= count:
            held = said[1]
        elif withhold and incarnation is not None and count > 0:
            withheld = count
        mark = _TableMark(
            sighted=True,
            incarnation=incarnation,
            accounted=count,
            overflowed=False,
            heard=hashed_map(
                {key: heard for key, heard in mark.heard.items() if key[0] == incarnation and key[1] > count}
            ),
            spans=mark.spans if mark.incarnation == incarnation else (),
            held=held,
            held_known=held is not None,
            withheld_from=withheld,
        )
        self._tables = with_entry(self._tables, table_name, _spanned(self._moved_on(mark)))

    def _record(self, table_name: str, token: str, *, rows: int, of: int) -> None:
        """count ``rows`` rows of the advance that wrote ``token``, and move the mark on if it can.

        :param table_name: the table
        :ptype table_name: str
        :param token: the generation the advance wrote
        :ptype token: str
        :param rows: how many of its rows are being counted
        :ptype rows: int
        :param of: how many rows the advance covered
        :ptype of: int
        :return: nothing
        :rtype: None
        """
        mark = self._tables.get(table_name)
        parts = split_generation_token(token)
        if mark is None or parts is None or of < 1:
            # not followed; or a token that cannot be counted, which the next pass sees as moved.
            return
        incarnation, count = parts
        if mark.sighted and incarnation == mark.incarnation and count <= mark.accounted:
            return
        heard = mark.heard.get(parts)
        if heard is None:
            if len(mark.heard) >= _MAX_REMEMBERED_ADVANCES:
                if not mark.overflowed:
                    # once full, an advance more changes nothing: never the mark rebuilt again a count
                    self._tables = with_entry(self._tables, table_name, replace(mark, overflowed=True))
                return
            heard = _Heard(rows=rows, of=of)
        else:
            heard = _Heard(rows=heard.rows + rows, of=heard.of)
        self._tables = with_entry(
            self._tables, table_name, self._moved_on(replace(mark, heard=with_entry(mark.heard, parts, heard)))
        )

    @staticmethod
    def _moved_on(mark: _TableMark) -> _TableMark:
        """``mark`` moved past every advance heard in full that directly follows it.

        :param mark: the table's mark
        :ptype mark: _TableMark
        :return: the mark moved on (``mark`` itself when none follows)
        :rtype: _TableMark
        """
        incarnation = mark.incarnation
        if not mark.sighted or incarnation is None:
            return mark
        accounted = mark.accounted
        while True:
            following = mark.heard.get((incarnation, accounted + 1))
            if following is None or following.rows < following.of:
                break
            accounted += 1
        if accounted == mark.accounted:
            return mark
        # each passed advance unset alone: a move past a few never rebuilds every advance still waiting
        heard = mark.heard
        held, known = mark.held, mark.held_known
        if held is None and mark.accounted > 0:
            # the mark was its own data: it stays there unless a record a reader sees is passed below
            held = mark.accounted
        for passed in range(mark.accounted + 1, accounted + 1):
            entry = heard.get((incarnation, passed))
            if entry is not None and entry.data:
                # the mark moved onto an advance heard: the table's record, so the data stands at it; never onto
                # quiet-time cleanup's own record (passed), which changes nothing a reader sees
                held, known = passed, True
            heard = without_entry(heard, (incarnation, passed))
        return _spanned(replace(mark, accounted=accounted, heard=heard, held=held, held_known=known))

    def judge(self, table_name: str, token: str | None) -> GenerationVerdict:
        """compare a generation just read with the table's mark, changing nothing.

        :param table_name: the followed table
        :ptype table_name: str
        :param token: the table's generation as its store holds it now, or ``None`` when the store
            holds none. A generation older than the mark, under the mark's incarnation, is one
            whose advances were all accounted for already: a watcher is handed each generation
            in turn, and the broadcasts of a later one may have arrived first
        :ptype token: str | None
        :return: the verdict
        :rtype: GenerationVerdict
        :raises KeyError: when ``table_name`` is not followed
        """
        mark = self._tables[table_name]
        incarnation, count = self._parts(token)
        verdict = GenerationVerdict.CURRENT
        if not mark.sighted:
            verdict = GenerationVerdict.FIRST_SIGHT
        elif mark.incarnation is None and incarnation is not None:
            # the store held no generation when the mark was taken, so the first incarnation minted
            # since is this mark's own: every advance of it is one this pod may have missed
            verdict = GenerationVerdict.MISSED
        elif incarnation != mark.incarnation:
            verdict = GenerationVerdict.REPLACED
        elif count > mark.accounted or mark.overflowed:
            verdict = GenerationVerdict.MISSED
        return verdict

    @staticmethod
    def _parts(token: str | None) -> tuple[str | None, int]:
        """a generation's incarnation and count, for comparison with a mark.

        :param token: the generation, or ``None`` when its store holds none
        :ptype token: str | None
        :return: ``(incarnation, count)``; a token that is not ``{incarnation}:{count}`` is its own
            incarnation at count zero, so it compares unequal to every mark but itself
        :rtype: tuple[str | None, int]
        """
        if token is None:
            return None, 0
        parts = split_generation_token(token)
        return parts if parts is not None else (token, 0)


class HeldMarks(Mapping[str, str | None]):
    """a copy's change's marks as consumers read them: each table's mark at the data it holds
    (:meth:`GenerationMarks.held_at`), with the walk's own marks beside them as :attr:`resume`.

    **Why two** (owner's ruling 2026-12-15): consumers compare a copy's marks by token (a cut's listing against the
    copy's position, ``cut_claims.reaches``), so two copies holding the same rows must hold the same marks: the data's.
    A checkpoint records :attr:`resume`, the walk's: a restart walks the log from it, and a quiet table's walk mark is
    kept inside the log's retention (``quiet_marks_tick``), where its newest record may long have left the log (a
    restart from that would be judged ``aged_out``). Nothing of the table lies between the two
    (:meth:`GenerationMarks.held`).

    **Why** :attr:`withheld` (owner-approved, cobalt dev 2026-12-16): a table whose mark is withheld (a full's floor
    adopted with no data mark, :meth:`GenerationMarks.adopt_full`) reads None here, as a table with no mark does. A
    consumer must tell the two apart: a reports set pass that took a withheld table for one the copy holds no change of
    would record the set's position without it. Built with the marks, under the same pin and with no await between,
    so the two never disagree.

    **Why** :attr:`derived_whole` (owner-approved, cobalt dev 2026-12-16): a state published after a cold start and
    before the follower's whole settle holds the copy's derived tables empty (``CopyFollower.current``'s why: a reports
    move pinned c-21 ~0.7 s before the filled c-22 and wrote cuts 443 derived rows short). A consumer writing from the
    state waits on one that says False.

    Immutable, read on any thread: every field is built once and never changed.

    :ivar resume: the walk's marks, table -> token (``CopyFollower``'s stamp marks)
    :ivar withheld: the tables whose mark reads None because it is withheld (:meth:`GenerationMarks.withheld_at`),
        never a table with no mark at all
    :ivar derived_whole: whether the pinned state's derived tables are filled: False only for a state published
        before the whole settle after a start not wholly from a checkpoint (``CopyFollower.current``)
    :ivar labelled: each table's mark the change's label holds at, read at its data as the marks are: at or past
        each table's mark, past it while nothing of the table is left but changes of scopes the label holds
        (``CopyFollower._marks_labelled``). What a writer judges each scope by (``scope_standing``'s rule; why: reports'
        prod 2026-12-20, a dead write's held changes kept the table's mark below the head and readiness refused every
        state). The marks themselves for a change no pass labelled
    """

    __slots__ = ("_held", "derived_whole", "labelled", "resume", "withheld")

    def __init__(
        self,
        resume: Mapping[str, str | None],
        marks: GenerationMarks,
        *,
        derived_whole: bool = True,
        labelled: Mapping[str, str | None] | None = None,
    ) -> None:
        """read each of ``resume``'s marks at its data through ``marks``.

        :param resume: the walk's marks of the change
        :ptype resume: Mapping[str, str | None]
        :param marks: the registry's marks, whose stretches place each
        :ptype marks: GenerationMarks
        :param derived_whole: whether the pinned state's derived tables are filled (read before the pin)
        :ptype derived_whole: bool
        :param labelled: the walk's marks the change's label holds at (``CopyFollower._marks_labelled``); None or
            empty for ``resume``
        :ptype labelled: Mapping[str, str | None] | None
        :return: nothing
        :rtype: None
        """
        self.derived_whole: bool = derived_whole
        self.resume: Mapping[str, str | None] = frozen(resume)
        self._held: Mapping[str, str | None] = frozen(
            {name: marks.held_at(name, token) for name, token in resume.items()}
        )
        self.withheld: frozenset[str] = frozenset(
            name for name, token in resume.items() if marks.withheld_at(name, token)
        )
        self.labelled: Mapping[str, str | None] = (
            frozen({name: marks.held_at(name, token) for name, token in labelled.items()}) if labelled else self._held
        )

    def __getitem__(self, table: str) -> str | None:
        """the table's mark at its data.

        :param table: the table
        :ptype table: str
        :return: its token, or None
        :rtype: str | None
        :raises KeyError: when the change names no mark of the table
        """
        return self._held[table]

    def __iter__(self) -> Iterator[str]:
        """the tables.

        :return: their names
        :rtype: Iterator[str]
        """
        return iter(self._held)

    def __len__(self) -> int:
        """how many tables.

        :return: the count
        :rtype: int
        """
        return len(self._held)

    def __repr__(self) -> str:
        """both maps, for a log line or an assertion.

        :return: the text
        :rtype: str
        """
        return (
            f"HeldMarks({dict(self._held)!r}, resume={dict(self.resume)!r}, withheld={sorted(self.withheld)!r}, "
            f"derived_whole={self.derived_whole!r})"
        )


#: the three class registries below are replaced whole under this lock: a class can be defined on any thread (an
#: import on a worker thread), and two registering at once must both stay
_CLASSES_LOCK: Final = threading.Lock()

#: every collection class defined in this process whose committed writes advance its table's write
#: generation: switched on (``write_generation = WRITE_GENERATION``), or caching absences. Joined
#: by :meth:`BaseCollection.__init_subclass__` (:func:`note_generation_class`), read by :func:`tables_with_write_generation`.
#: Held weakly, so a class defined and dropped (a test's) leaves with it.
_GENERATION_CLASSES: FrozenWeakSet[type] = FrozenWeakSet()


def note_generation_class(cls: type) -> None:
    """record a collection class whose committed writes advance its table's write generation.

    Called by ``BaseCollection.__init_subclass__`` for each such class it defines; read by
    :func:`tables_with_write_generation`.

    :param cls: the collection class
    :ptype cls: type
    :return: nothing
    :rtype: None
    """
    global _GENERATION_CLASSES
    with _CLASSES_LOCK:
        _GENERATION_CLASSES = _GENERATION_CLASSES.with_item(cls)


def table_named_by_class(cls: type) -> str | None:
    """the table a collection class names without being built, or ``None``.

    The one derivation of "which table does this class name": the hub's broker reads it, through
    :func:`tables_with_write_generation`, to decide which tables to advance, and the
    one-class-per-table census (``threetears.enforcement.collection_census``) reads it to prove
    there is one class per table. Two copies could disagree on a class, and the census would then
    pass a layout the broker reads differently.

    :param cls: a collection class
    :ptype cls: type
    :return: a ``schema``'s ``name``, or what a ``table_name`` property answers with the class
        standing in for an instance; ``None`` when the table is named per instance
    :rtype: str | None
    """
    name = getattr(getattr(cls, "schema", None), "name", None)
    if isinstance(name, str):
        return name
    prop = inspect.getattr_static(cls, "table_name", None)
    if isinstance(prop, property) and prop.fget is not None:
        try:
            answer: Any = prop.fget(cls)
        except AttributeError, TypeError:
            # NOSILENT: the class standing in for an instance has no instance attributes, and that is the answer: a
            # getter that needs an instance names its table per instance. Anything else it raises is a bug, and propagates.
            return None
        return answer if isinstance(answer, str) else None
    return None


def tables_with_write_generation() -> frozenset[str]:
    """every table whose committed writes advance its write generation, by the classes defined here.

    What the hub's L3 broker reads to decide which tables to advance after committing a pod's
    write: the pod's collection and the broker's answer come from the same class, so they agree
    exactly when one class names the table. A table is in the set when a collection class this
    process has imported declares ``write_generation = WRITE_GENERATION`` or caches absences
    (``negative_cache_max_age``), and names its table on the class. A class whose table is named
    per instance is not readable here, and its table is not in the set: a pod switching such a
    table on is told by its own advance, which raises, that the broker advanced nothing.

    :return: the table names
    :rtype: frozenset[str]
    """
    return frozenset(name for name in map(table_named_by_class, list(_GENERATION_CLASSES)) if name is not None)


def has_write_generation(table_name: str) -> bool:
    """whether ``table_name``'s committed writes advance its write generation, by the classes defined here.

    The per-table lookup of :func:`tables_with_write_generation`. A table no module listed under the
    ``threetears.collections`` entry points declares answers ``False`` (the fallback) and is reported
    (:func:`~threetears.core.collections.undeclared_tables.report_undeclared_table`). NEXT RELEASE: refused.

    :param table_name: the table
    :ptype table_name: str
    :return: whether it is switched on
    :rtype: bool
    """
    if table_name in tables_with_write_generation():
        return True
    report_undeclared_table(table_name, "write_generation")
    return False


def primary_key_of_table(table_name: str) -> tuple[str, ...] | None:
    """the primary key columns of ``table_name``, as the collection classes defined here declare it.

    For a writer that must name rows of a table it holds no collection for -- a delete's foreign-key
    action reaching it -- so its epoch is keyed, never the whole table.

    :param table_name: the table
    :ptype table_name: str
    :return: the columns in declared order; ``None`` when no class here names the table, or two disagree
    :rtype: tuple[str, ...] | None
    """
    found: set[tuple[str, ...]] = set()
    for cls in list(_GENERATION_CLASSES):
        if table_named_by_class(cls) != table_name:
            continue
        declared = getattr(cls, "primary_key_column", None)
        if isinstance(declared, str):
            found.add((declared,))
        elif isinstance(declared, tuple) and all(isinstance(column, str) for column in declared):
            found.add(declared)
    return found.pop() if len(found) == 1 else None


#: every collection class defined in this process that commits its writes in NATS first
#: (``BaseCollection.l2_first``), joined by :func:`note_l2_first_class`.
_L2_FIRST_CLASSES: FrozenWeakSet[type] = FrozenWeakSet()


def note_l2_first_class(cls: type) -> None:
    """record a collection class that commits its writes in NATS first.

    :param cls: the collection class
    :ptype cls: type
    :return: nothing
    :rtype: None
    """
    global _L2_FIRST_CLASSES
    with _CLASSES_LOCK:
        _L2_FIRST_CLASSES = _L2_FIRST_CLASSES.with_item(cls)


def _tables_written_l2_first() -> frozenset[str]:
    """every table whose writes commit in NATS first, by the classes defined here.

    Such a table's epoch is advanced, naming its rows, before its row reaches L3; an L3 write of it
    (the writer's own, or the saver's) is already covered. So a lost write's recovery
    (:mod:`threetears.core.collections.lost_writes`) never advances one again from its notes.

    :return: the table names
    :rtype: frozenset[str]
    """
    return frozenset(name for name in map(table_named_by_class, list(_L2_FIRST_CLASSES)) if name is not None)


def written_l2_first(table_name: str) -> bool:
    """whether ``table_name``'s writes commit in NATS first, by the classes defined here.

    The per-table lookup of :func:`_tables_written_l2_first`. A table no module listed under the
    ``threetears.collections`` entry points declares answers ``False`` (the fallback) and is reported
    (:func:`~threetears.core.collections.undeclared_tables.report_undeclared_table`). NEXT RELEASE: refused.

    :param table_name: the table
    :ptype table_name: str
    :return: whether it commits L2-first
    :rtype: bool
    """
    if table_name in _tables_written_l2_first():
        return True
    report_undeclared_table(table_name, "l2_first")
    return False


#: every collection class defined in this process that declares its table's schema on the class (a ``schema``
#: attribute naming its table), joined by :func:`note_schema_class` and read by :func:`schema_of_table`.
_SCHEMA_CLASSES: FrozenWeakSet[type] = FrozenWeakSet()


def note_schema_class(cls: type) -> None:
    """record a collection class that declares its table's schema on the class.

    :param cls: the collection class
    :ptype cls: type
    :return: nothing
    :rtype: None
    """
    global _SCHEMA_CLASSES
    with _CLASSES_LOCK:
        _SCHEMA_CLASSES = _SCHEMA_CLASSES.with_item(cls)


def schema_of_table(table_name: str) -> Any | None:
    """the schema (``TableSchema``) the collection classes defined here declare for ``table_name``.

    For a writer that rewrites rows of a table it holds no collection for (a user merge's repoint,
    ``merge.repoint_user_rows``) and must still write them as the table's own writes do: a stamped table's epoch
    risen (``stamped_values``), so a restore and every follower hear the rows.

    :param table_name: the table
    :ptype table_name: str
    :return: the first declaration found; None when no class defined here names the table with one. A table no module
        listed under the ``threetears.collections`` entry points declares gets None too, and is reported
        (:func:`~threetears.core.collections.undeclared_tables.report_undeclared_table`). NEXT RELEASE: refused.
    :rtype: TableSchema | None
    """
    for cls in list(_SCHEMA_CLASSES):
        schema = getattr(cls, "schema", None)
        if getattr(schema, "name", None) == table_name:
            return schema
    report_undeclared_table(table_name, "schema")
    return None


#: every collection class defined in this process that declares a tenancy, joined by
#: :func:`note_tenancy_class` and read by :func:`tenancy_of_table`.
_TENANCY_CLASSES: FrozenWeakSet[type] = FrozenWeakSet()


def note_tenancy_class(cls: type) -> None:
    """record a collection class that declares its table's tenancy.

    :param cls: the collection class
    :ptype cls: type
    :return: nothing
    :rtype: None
    """
    global _TENANCY_CLASSES
    with _CLASSES_LOCK:
        _TENANCY_CLASSES = _TENANCY_CLASSES.with_item(cls)


@dataclass(frozen=True, slots=True)
class CollectionClasses:
    """every collection class the four class registries hold, as one value: what :func:`restore_collection_classes`
    puts back.

    A test harness holds a test module's own classes to that module's tests
    (``threetears.core.testing.declaration_isolation``): the registries are per process, so a class one test module
    defines at import naming a table (``role_assignments``, keyed by ``id``) answered for that table in every other
    module the same process collects: two classes disagreeing, :func:`primary_key_of_table` gave None, and acl's
    namespace delete read no grant it cascades to (CI's integration step, 2026-11-30).

    :ivar generation: :func:`note_generation_class`'s
    :ivar l2_first: :func:`note_l2_first_class`'s
    :ivar schema: :func:`note_schema_class`'s
    :ivar tenancy: :func:`note_tenancy_class`'s
    """

    generation: FrozenWeakSet[type]
    l2_first: FrozenWeakSet[type]
    schema: FrozenWeakSet[type]
    tenancy: FrozenWeakSet[type]


def collection_classes() -> CollectionClasses:
    """every class the registries hold now, as one value.

    :return: the registries
    :rtype: CollectionClasses
    """
    with _CLASSES_LOCK:
        return CollectionClasses(_GENERATION_CLASSES, _L2_FIRST_CLASSES, _SCHEMA_CLASSES, _TENANCY_CLASSES)


def restore_collection_classes(saved: CollectionClasses) -> None:
    """put back the registries :func:`collection_classes` returned, dropping every class noted since.

    :param saved: the registries to put back
    :ptype saved: CollectionClasses
    :return: nothing
    :rtype: None
    """
    global _GENERATION_CLASSES, _L2_FIRST_CLASSES, _SCHEMA_CLASSES, _TENANCY_CLASSES
    with _CLASSES_LOCK:
        _GENERATION_CLASSES, _L2_FIRST_CLASSES, _SCHEMA_CLASSES, _TENANCY_CLASSES = (
            saved.generation,
            saved.l2_first,
            saved.schema,
            saved.tenancy,
        )


def tenancy_of_table(table_name: str) -> Tenancy:
    """the tenancy the classes defined here declare for ``table_name``.

    What a pod's change-log reader picks a table's keys by (:class:`~threetears.core.tenancy.PodTenants`),
    and what a writer that knows the schema it wrote in names a rowless change's tenant by: the same
    declaration the table's records are keyed by.

    :param table_name: the table
    :ptype table_name: str
    :return: the first declaration found; :data:`~threetears.core.tenancy.TENANCY_UNDECLARED` when no class
        defined here names the table with one. A table no module listed under the ``threetears.collections``
        entry points declares gets that fallback too, and is reported
        (:func:`~threetears.core.collections.undeclared_tables.report_undeclared_table`). NEXT RELEASE: refused.
    :rtype: Tenancy
    """
    declared = _declared_tenancy(table_name)
    if declared is not None:
        return declared
    report_undeclared_table(table_name, "tenancy")
    return TENANCY_UNDECLARED


def _declared_tenancy(table_name: str) -> Tenancy | None:
    """the tenancy the first class defined here that names ``table_name`` declares, reporting nothing.

    :param table_name: the table
    :ptype table_name: str
    :return: that declaration; ``None`` when no class defined here names the table with one
    :rtype: Tenancy | None
    """
    for cls in list(_TENANCY_CLASSES):
        if table_named_by_class(cls) == table_name:
            tenancy = getattr(cls, "tenancy", None)
            if isinstance(tenancy, Tenancy):
                return tenancy
    return None


async def advance_for_write(
    source: GenerationSource,
    table_name: str,
    rows: Sequence[ChangedRow] | None,
    *,
    schema: str | None,
    keys_unknown: bool = False,
    tenancy: Tenancy | None = None,
    partition: Mapping[str, str] | None = None,
    noted_between: tuple[datetime, datetime] | None = None,
    prefixes: Sequence[Mapping[str, str]] | None = None,
    reason: str | None = None,
    delta_file: str | None = None,
    scopes: Sequence[str] | None = None,
    unconfirmed_delta_file: str | None = None,
    unconfirmed_writer: str | None = None,
    repair: bool = True,
    s_min: int | None = None,
    cleanup_floor: int | None = None,
    s_max: int | None = None,
    owed_delta_file: str | None = None,
    owed_kind: OwedKind | None = None,
    copy_prefixes: Sequence[Mapping[str, str]] | None = None,
    unconfirmed_outcome: Mapping[str, Any] | None = None,
    keep: bool | None = None,
) -> str | None:
    """advance ``table_name`` after a write that ran in ``schema``, each record under the tenant its table declares.

    For a writer that runs other principals' statements and knows the schema they ran in (the hub's broker): a
    pod names no tenant (``ChangedRow.tenant`` is never sent), so the writer names it here, by the one rule. An
    agent-schema table's records, rowless ones too, go under ``schema``'s tenant; a table with a tenant column
    names each row's from the row, and its rowless records go on ``_all``; any other table's go on ``_all``.

    :param source: the writer's generation source
    :ptype source: GenerationSource
    :param table_name: the table
    :ptype table_name: str
    :param rows: the rows the committed write changed; ``None`` when its reach is the whole table
    :ptype rows: Sequence[ChangedRow] | None
    :param schema: the schema the write ran in; ``None`` when it names none
    :ptype schema: str | None
    :param keys_unknown: the writer named no rows and did not change the whole table; requires ``rows=None``
    :ptype keys_unknown: bool
    :param tenancy: the table's tenancy, for a writer that knows it otherwise than by a class it imported: a table
        switched on by its trigger alone, which no class here declares, lives in the schema its write ran in
        (:func:`~threetears.core.collections.lost_writes.tables_switched_by_epoch`), so it is
        :data:`~threetears.core.tenancy.TENANT_BY_SCHEMA`. ``None`` reads the classes (:func:`tenancy_of_table`)
    :ptype tenancy: Tenancy | None
    :param partition: for a whole-table change that is a load from files, the columns its rows hold and their values
        as text (the load's constants): the record names it, so a follower reads those rows again, not the table
    :ptype partition: Mapping[str, str] | None
    :param noted_between: for a keys-unknown change (rows too many to name), the database clock's bracket of the
        commit's change notes on its connection: the record names it, so a follower resolves the keys from the notes
    :ptype noted_between: tuple[datetime, datetime] | None
    :param prefixes: for a whole-table change of a load or a clear, the key prefixes it reached
        (:attr:`~threetears.core.collections.epoch_change.EpochChange.prefixes`): a follower reads each as a key range
    :ptype prefixes: Sequence[Mapping[str, str]] | None
    :param reason: for a whole-table change, ``"reset"`` for an operator's reset; a follower reads the table again as
        on a first start
    :ptype reason: str | None
    :param delta_file: the commit's delta file of the table (``EpochChange.delta_file``), which every record of the
        advance names: the broker passes the one its commit request named (``DELTA_FILES_FIELD``); ``None`` takes the
        one the commit being settled in this context named (``naming_delta_files``), none when it named none
    :ptype delta_file: str | None
    :param scopes: for a keys-unknown change of a commit that saved a delta file, the scopes its transaction touched
        (``EpochChange.scopes``, decision 31): the broker passes the ones its commit request named
        (``COMMIT_SCOPES_FIELD``); ``None`` takes the ones the commit being settled in this context named
        (``naming_commit_scopes``). Named only on a keys-unknown record that names a delta file
    :ptype scopes: Sequence[str] | None
    :param unconfirmed_delta_file: a whole-table change's file of a load request that failed after it may have
        committed some rows (``EpochChange.delta_file_unconfirmed``): the broker passes the one the request named;
        ``None`` takes the one named in this context (``naming_unconfirmed_delta_files``), none when none is
    :ptype unconfirmed_delta_file: str | None
    :param unconfirmed_writer: beside ``unconfirmed_delta_file`` on a load's intent record, written before its first
        commit, the loading writer's beat key (``EpochChange.unconfirmed_writer``); ``None`` names none
    :ptype unconfirmed_writer: str | None
    :param repair: hand a failed advance to the process's writer ledger for retry (``advance_recording``); ``False``
        for an advance whose failure the caller answers itself, so no retry lands after it (a load's intent record,
        whose failure stops the load before its first commit)
    :ptype repair: bool
    :param s_min: the commit's lowest row epoch (``EpochChange.s_min``), named by every record of the advance: the
        broker passes the one its commit request named (``COMMIT_S_MIN_FIELD``); ``None`` takes the one the commit
        being settled in this context named (``naming_commit_s_min``); a write that joined no transaction, the lowest
        stamp its statements carried (``taken_statement_stamp``); none when none is named
    :ptype s_min: int | None
    :param cleanup_floor: the write was quiet-time cleanup's own delete (``EpochChange.cleanup_floor``): the broker
        passes the floor its request named (``CLEANUP_FLOOR_FIELD``); ``None`` takes the enclosing ``cleanup_deleting``
        block's (``advance_recording``), none outside one
    :ptype cleanup_floor: int | None
    :param s_max: the commit's highest row epoch (``EpochChange.s_max``), named by every record of the advance beside
        ``s_min``: the broker passes the one its commit request named (``COMMIT_S_MAX_FIELD``); ``None`` takes the one
        the commit being settled in this context named (``naming_commit_s_max``), and only with that commit's
        ``s_min``: a write that joined no transaction names none (its statement stamp is a lowest, never a bracket)
    :ptype s_max: int | None
    :param owed_delta_file: a file the table's owning writer owes (``EpochChange.delta_file_owed``): for a writer that
        cannot write the table's file itself (the hub resetting a table, lost-write recovery), named only for an owner
        that declared it confirms owed files. Never beside another file: a commit naming its own file names no owed one.
        Named only where every record goes under the key the owner reads (:func:`~threetears.core.tenancy.owner_reads`)
    :ptype owed_delta_file: str | None
    :param owed_kind: what the owed file holds, ``cleared`` or ``keys``
    :ptype owed_kind: OwedKind | None
    :param copy_prefixes: for a whole-table change of key prefixes naming its delta file, the key prefixes the commit
        dropped from the copy only (``EpochChange.copy_prefixes``): the broker passes the ones its commit request named
        (``COPY_PREFIXES_FIELD``'s ``copy``); a direct pool's settle passes its own. None names none
    :ptype copy_prefixes: Sequence[Mapping[str, str]] | None
    :param unconfirmed_outcome: beside ``unconfirmed_delta_file`` on the record of a load that stopped, exactly what of
        the request landed (``EpochChange.unconfirmed_outcome``): the broker passes its ``L3LoadOutcome`` (the hub
        reads this parameter from the signature before it passes it). Named only beside an unconfirmed file; ``None``
        names none, and its writer confirms the file from L3 by key as before
    :ptype unconfirmed_outcome: Mapping[str, Any] | None
    :param keep: whether the table has a durable list of delta files, so its records are appended kept until the list
        holds them (plan 2 T7b): the broker passes whether its request named the table in ``COMMIT_LISTED_FIELD``;
        ``None`` takes whether the commit being settled in this context named it (``naming_listed_tables``), not kept
        when it named none
    :ptype keep: bool | None
    :return: the token the advance wrote, as :func:`~threetears.core.collections.epoch_change.advance_recording`
    :rtype: str | None
    :raises SchemaTenantUnknownError: when the table is declared per schema, the source records changes itself,
        and the write names no schema: never put on ``_all``, where none of its pods read it
    :raises GenerationUnavailableError: when the advance, or the record of its change, failed
    :raises ValueError: when ``keys_unknown`` is set with rows, or an owed file would be named under a key its owner
        does not read (a column table's rows under a customer's), before anything is advanced
    """
    tenancy = tenancy if tenancy is not None else tenancy_of_table(table_name)
    # a rowless record's key, and a schema table's rows': the one rule (record_tenant), ``_all`` for a schema table
    # whose write names no schema (refused just below when the source records changes itself)
    owner = record_tenant(schema or None, tenancy)
    named = rows_with_tenants(tenancy, rows) if rows else rows
    if tenancy.kind == "schema" and owner is None and records_changes(source):
        unnamed = rows is None or any(row.tenant is None for row in rows)
        if unnamed:
            raise SchemaTenantUnknownError(
                f"{table_name!r} is declared per schema and its write names no schema: its record would go on "
                f"_all, where none of its pods read it. Name the writer's schema "
                f"(CollectionRegistry.set_l3_schema, or the broker's schema=)"
            )
    if owed_delta_file is not None:
        # the owner writes an owed file only from a record its own reader finds (owner_reads): every record of this
        # advance goes under the owner's key, or none names the file. Refused, not dropped: the caller named it
        keys = {owner} if not named else {row.tenant or owner for row in named}
        stray = sorted(str(key) for key in keys if not owner_reads(schema, tenancy, key))
        if stray:
            raise ValueError(
                f"{table_name!r}'s owed file would be named under {stray}, a key its owner (schema {schema!r}) never "
                f"reads: an owed file is named only on the owner's key"
            )
    # an owed file is the record's only file: the context's commit names none for a write it did not make
    file = delta_file if delta_file is not None or owed_delta_file is not None else named_delta_files().get(table_name)
    unconfirmed = (
        unconfirmed_delta_file
        if unconfirmed_delta_file is not None or owed_delta_file is not None
        else named_unconfirmed_delta_files().get(table_name)
    )
    # a one-statement stamped write is its own commit, so its record names its own stamp (taken_statement_stamp); a
    # transaction's commit names its lowest (naming_commit_s_min). Taken either way, so the next advance starts afresh
    statement = taken_statement_stamp(table_name)
    committed = named_commit_s_min()
    lowest = s_min if s_min is not None else committed if committed is not None else statement
    # the bracket's top only beside the s_min it brackets: the caller's own pair, or the settled commit's pair. A
    # statement's stamp has no top, and a caller's s_min with the context's s_max would pair two commits' stamps
    highest = s_max if s_max is not None else named_commit_s_max() if s_min is None and committed is not None else None
    token = await advance_recording(
        source,
        table_name,
        named,
        keys_unknown=keys_unknown,
        tenant=owner,
        partition=partition if rows is None else None,
        noted_between=noted_between if keys_unknown else None,
        prefixes=prefixes if rows is None else None,
        reason=reason if rows is None else None,
        delta_file=file,
        # only a keys-unknown record of a commit with a delta file: its keys are in that file alone (decision 31)
        scopes=(scopes if scopes is not None else named_commit_scopes()) if keys_unknown and file else None,
        unconfirmed_delta_file=unconfirmed,
        unconfirmed_writer=unconfirmed_writer if unconfirmed is not None else None,
        unconfirmed_outcome=unconfirmed_outcome if unconfirmed is not None else None,
        repair=repair,
        s_min=lowest,
        cleanup_floor=cleanup_floor,
        s_max=highest,
        owed_delta_file=owed_delta_file,
        owed_kind=owed_kind,
        copy_prefixes=copy_prefixes if rows is None else None,
        keep=keep if keep is not None else table_name in named_listed_tables(),
    )
    if isinstance(token, str) and token:
        # a commit settling in this context collects it: a writer folds its delta files by the generation it wrote
        # (CallerTransaction.committed_generations)
        note_advanced_generation(table_name, token)
    return token
