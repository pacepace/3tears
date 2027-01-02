"""base collection with three-tier caching.

composite primary keys are first-class. a subclass declares
``primary_key_column = "memory_id"`` for single-pk tables (the default
shape) or ``primary_key_column = ("conversation_id", "item_id")`` for
composite-pk tables. internally, every cache-keying path normalizes
the declared pk and caller-supplied id into a tuple via
:meth:`BaseCollection.normalize_pk`; the L1 (SQLite / DuckDB), L2
(NATS KV), and L3 (pluggable durable backend — SQL, git, …) tiers all
accept the tuple uniformly.
the invalidation wire envelope carries ``ids`` (plural, always an
array) matching the pk column order, so single-pk emits a length-1
array and composite-pk emits a length-N array.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Final, Generic, Literal, NoReturn, TypeVar, cast
from uuid import uuid7

from sqlalchemy import Column, Float, MetaData, String, Table, Text

from threetears.interfaces.keyed.rows import KeyColumn, KeyColumns
from threetears.core._bridge import fire_and_forget, sync_await
from threetears.core.loop_turns import LoopTurns, called_in_turns, stepped
from threetears.core.backends.broker_generation import (
    named_commit_generation,
    naming_changed_rows,
    naming_commit_s_min,
)
from threetears.core.backends.protocol import L3Backend, L3PoolLike
from threetears.core.cache import MISSING
from threetears.core.cache.base import NonFiniteNumericError
from threetears.core import keyed
from threetears.core.keyed import Fragment, Sort, inline_l1, run_inline
from threetears.core.collections.tier_reads import ReadTier, record_tier_read
from threetears.core.collections.bypassing_write import BypassingWrite
from threetears.core.collections.caller_transaction import CallerTransaction, outcome_known, shared_advance_for
from threetears.core.collections.delta_files import (
    DeltaFileRefusedError,
    TableDelta,
    entity_key_batch,
    packed_entity_keys,
)
from threetears.core.collections.invalidation_rows import invalidation_batches
from threetears.core.collections.epoch_change import (
    EPOCH_CHANGE_MAX_AGE,
    ChangedRow,
    EpochChange,
    changed_row_runs,
    WholeReach,
    epoch_change_record,
    key_text,
    read_epoch_change,
    records_changes,
)
from threetears.core.collections.delete_cascade import (
    CascadedRows,
    DeleteCascade,
    DeleteRestrict,
    announce_delete_cascade,
    apply_delete_cascade,
    read_delete_cascade,
    refuse_restricted_delete,
    refuse_unappliable_cascade,
)
from threetears.core.collections.flush import FlushStrategy, WriteBuffer
from threetears.core.ddl.tenant_moves import taken_moves
from threetears.core.tenancy import TENANCY_UNDECLARED, Tenancy, owner_reads, record_tenant, rows_with_tenants
from threetears.core.collections.generation import (
    WRITE_GENERATION,
    WRITE_GENERATION_UNDECLARED,
    L2WriteGeneration,
    NoWriteGeneration,
    UndeclaredWriteGeneration,
    WriteGeneration,
    WriteGenerationDeclaration,
    advance_for_write,
    note_generation_class,
    note_schema_class,
    note_l2_first_class,
    note_tenancy_class,
    source_reads,
    split_generation_token,
    table_named_by_class,
    tables_with_write_generation,
)
from threetears.core import packed_keys
from threetears.core.collections.l1_fence import KeyTicket, L1Fence, ScanReadTicket
from threetears.core.collections.l2_degrade import degrade_l2, delete_when_back, out_of_reach
from threetears.core.collections.l2_first import L2First, L2FirstEpochs, L2FirstSupport
from threetears.core.collections.l2_shape import (
    L2_CODEC_VERSION,
    L2ShapeMismatch,
    count_shape_mismatch,
    shape_digest,
    shape_header,
    without_shape_header,
)
from threetears.core.collections.l2_order import (
    L2_ORDER_COLUMNS,
    L2Order,
    l2_order_of,
    with_l2_order,
    without_l2_order,
)
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import CoreConfig
from threetears.core.entities.base import BaseEntity, derive_addressing_id
from threetears.core.frozen_state import EMPTY, hashed_map, with_entry
from threetears.core.exceptions import (
    L2LostError,
    ChangeLogKeyRefusedError,
    ConcurrentModificationError,
    CorruptCacheEntry,
    GenerationNotCommittedError,
    GenerationUnavailableError,
    L2EpochRegressedError,
    L2ScopeNotConfiguredError,
    L2WriteRefusedError,
    SchemaTenantUnknownError,
    SplitTenancyError,
)
from threetears.nats.errors import KvError
from threetears.observe import BuildOnce, contain, get_logger, set_span_attribute, slow_path, traced
from threetears.observe.metrics import counter
from threetears.core.eviction import HITS, MISSES, Declared, Policy, Tier, policies_declared
from threetears.core.cache.l1_lru import L1_EVICTION_INFO
from threetears.interfaces.errors import PicklesWhole

if TYPE_CHECKING:
    # annotation-only: importing these eagerly would load the NATS client into
    # every L1-only consumer of this module. the `isinstance` below tests the
    # local `_NatsClientFromRegistry` sentinel, not `NatsClient`.
    from threetears.nats import KvPublisher
    from threetears.nats.kv import KvBucketLike

__all__ = [
    "NATS_CLIENT_FROM_REGISTRY",
    "NO_L2",
    "BaseCollection",
    "CasMutation",
    "DeleteCascade",
    "DeleteRestrict",
    "EntityT",
    "NoL2",
    "ScanReadTicket",
    "table_named_by_class",
    "tables_with_write_generation",
]

log = get_logger(__name__)

#: tables whose class declares no tenancy and that already logged it: one WARNING per table per process
_UNDECLARED_TENANCY_WARNED: BuildOnce[str, bool] = BuildOnce()


def _undeclared_tenancy_records() -> Any:
    # fetched where it is moved, never held at import: a fresh import of the package would register it twice
    return counter(
        "threetears_collection_tenancy_undeclared_records_total",
        description=(
            "change records of a table whose collection class declares no tenancy, so they go on the change log's "
            "_all key (every reader of the table sees them); declare one (threetears.core.tenancy)"
        ),
        label_names=("table",),
    )


def _unnamed_schema_message(table: str) -> str:
    """why a write to an agent-schema table with no schema named is refused.

    :param table: the table
    :ptype table: str
    :return: the message
    :rtype: str
    """
    return (
        f"{table!r} is declared TENANT_BY_SCHEMA and this process records its writes' changes itself, but its "
        f"registry names no schema: the records would go on _all, where none of the table's pods read it. Name the "
        f"schema the registry's L3 writes land in with CollectionRegistry.set_l3_schema(...)"
    )


#: a stand-in for the schema a table is kept in, to ask the key rule whether a class's reader reads its restored
#: records: the answer does not depend on which schema (both keys are derived from the same one)
_ANY_SCHEMA: Final = "any_schema"


def _refuse_split_tenancy(name: str, table: str, own: Tenancy, declared: Tenancy, *, carries_epoch: bool) -> None:
    """refuse, at class definition, a class whose tenancy and its ``TableSchema``'s key the table two ways.

    WHERE EACH IS READ. ``cls.tenancy`` keys the class's live writes (``_with_tenants``, ``_record_rows``) and its
    pod's reader (``tenancy_of_table`` -> ``PodTenants.keys_for``). ``TableSchema.tenancy`` is rendered into a table
    carrying an epoch's restore declaration (``TableSchema._restore_comment``, read back by
    ``table_restore._tenancy``), which the log restore and lost-write recovery key the table's changes by: the hub
    imports no consumer's classes. The class takes the schema's when it declares none (``__init_subclass__``), so the
    two are one declaration unless the class names its own. The schema is not derived from the class: its DDL is
    rendered with no class at all (the hub creates a pod's tables from the SDK's ``epoch_table_schema``).

    Refused: a class naming a tenancy its schema contradicts (kind or tenant column), and, over a table carrying an
    epoch whose schema names none, a class tenancy whose reader would never read the restored records' key
    (``owner_reads``): ``TENANT_BY_SCHEMA`` reads ``s-<schema>`` alone, restored on ``_all``. A class-only
    ``no_tenant`` or tenant column over such a table is read on ``_all`` too, so it stays (the hub's platform tables).

    :param name: the collection class's name
    :ptype name: str
    :param table: its ``TableSchema``'s table name
    :ptype table: str
    :param own: the class's tenancy, already taken from the schema where the class declared none
    :ptype own: Tenancy
    :param declared: its ``TableSchema``'s tenancy
    :ptype declared: Tenancy
    :param carries_epoch: the schema carries a row epoch, so its DDL writes a restore declaration
    :ptype carries_epoch: bool
    :return: nothing
    :rtype: None
    :raises SplitTenancyError: when the two would key the table's changes two ways
    """
    fix = (
        f"declare the tenancy once, on the TableSchema ({table!r}: tenancy=...), and drop {name}.tenancy: the "
        f"class reads its schema's, and the schema's is what the table's restore declaration records"
    )
    if declared.kind != "undeclared" and (own.kind, own.column) != (declared.kind, declared.column):
        raise SplitTenancyError(
            f"{name}.tenancy is {own!r} and its TableSchema {table!r} declares {declared!r}: its pod would "
            f"read the table by one and its restored changes be keyed by the other. To fix it, {fix}"
        )
    if (
        carries_epoch
        and declared.kind == "undeclared"
        and not owner_reads(_ANY_SCHEMA, own, record_tenant(_ANY_SCHEMA, declared))
    ):
        raise SplitTenancyError(
            f"{name}.tenancy is {own!r} and its TableSchema {table!r}, which carries an epoch, declares "
            f"none: its restore declaration names no tenancy, so a log restore and lost-write recovery key its "
            f"changes _all, a key its pod never reads. To fix it, {fix}"
        )


def _note_undeclared_tenancy(table: str) -> None:
    """count one change record of a table with no tenancy declaration, and WARN once for the table.

    :param table: the table
    :ptype table: str
    """
    _undeclared_tenancy_records().labels(table=table).inc()
    _UNDECLARED_TENANCY_WARNED.get(table, lambda: _warn_undeclared_tenancy(table))


def _warn_undeclared_tenancy(table: str) -> bool:
    """WARN, once per table (through :data:`_UNDECLARED_TENANCY_WARNED`), that it declares no tenancy.

    :param table: the table
    :ptype table: str
    :return: True, the mark that it was said
    :rtype: bool
    """
    log.warning(
        "collection class declares no tenancy; its change records go on the change log's _all key, readable by "
        "every reader of the table. Declare tenancy = TENANT_BY_SCHEMA, tenant_column(...) or no_tenant(reason)",
        extra={"extra_data": {"table": table}},
    )
    return True


#: tables whose change-log keys this process's pod was refused and that already said so: one ERROR per table
_REFUSED_CHANGE_LOG_SAID: BuildOnce[str, bool] = BuildOnce()


class PrefixNotLeadingError(PicklesWhole, ValueError):
    """a slice clear named a key prefix that does not lead the table's key (an older writer's partition): refused,
    never walked (decision 34 of ``docs/design-pod-delta-files.md``: old and new versions never run side by side, so no
    writer names one). L1 has no index to read such a prefix by; walking every key it holds was a whole read.

    :param table: the table
    :ptype table: str
    :param prefix: the prefix, its columns and their values as text
    :ptype prefix: Mapping[str, str]
    """

    def __init__(self, table: str, prefix: Mapping[str, str]) -> None:
        self.table = table
        self.prefix = dict(prefix)
        super().__init__(
            f"{table}: a slice clear's prefix {self.prefix} does not lead the key; refused, never walked (decision 34)"
        )


def _refused_prefix_drops() -> Any:
    # fetched where it is moved, never held at import: a fresh import of the package would register it twice
    return counter(
        "threetears_collection_prefix_drops_refused_total",
        description=(
            "slice clears refused because their key prefix does not lead the table's key (an older writer's "
            "partition; decision 34: versions never run side by side), never walked through L1"
        ),
        label_names=("table",),
    )


def _refused_change_log_reads() -> Any:
    # fetched where it is moved, never held at import: a fresh import of the package would register it twice
    return counter(
        "threetears_collection_change_log_refused_reads_total",
        description=(
            "write-generation reads of a table whose change-log keys this pod's tenants cannot read (a wiring error: "
            "the pod's schema is not the one its host grants), each answered from L3 with absence caching off"
        ),
        label_names=("table",),
    )


def _note_refused_change_log(exc: ChangeLogKeyRefusedError) -> None:
    """count a generation read refused for the pod's tenants, and say it at ERROR once for the table.

    Not the outage path: no retry fixes it, and an operator reading a passing warning would wait for a broker
    that is up. The line names the keys, the tenants the pod is wired with, and the fix.

    :param exc: the refusal
    :ptype exc: ChangeLogKeyRefusedError
    """
    _refused_change_log_reads().labels(table=exc.table).inc()
    _REFUSED_CHANGE_LOG_SAID.get(exc.table, lambda: _say_refused_change_log(exc))


def _say_refused_change_log(exc: ChangeLogKeyRefusedError) -> bool:
    """say at ERROR, once per table (through :data:`_REFUSED_CHANGE_LOG_SAID`), that its change-log keys are refused.

    :param exc: the refusal
    :ptype exc: ChangeLogKeyRefusedError
    :return: True, the mark that it was said
    :rtype: bool
    """
    log.error(
        "this pod cannot read the table's change-log keys, so its write generation is never readable and every "
        "absence goes to L3. The host grants a tool pod s-<its schema>.> (and an agent's pod s-<its agent schema>.>); "
        "check the pod's schema (PodTenants.schema) against the space its host granted",
        extra={
            "extra_data": {
                "table": exc.table,
                "keys": list(exc.keys),
                "tenants": repr(exc.tenants),
                "error": str(exc),
            }
        },
    )
    return True


EntityT = TypeVar("EntityT", bound=BaseEntity)

#: the L2 kind every collection's entries are held under (declared in :mod:`threetears.core.l2_sizes`)
_L2_KIND: Final = "collections"

#: the JetStream KV key grammar enforced by ``nats-server`` (``kv.go``).
#: a key (or, here, a key *body*) that falls outside this character set
#: is rejected with ``nats: JetStream.InvalidKeyError`` at runtime, so a
#: pk value carrying a colon / space / other out-of-grammar character
#: cannot be interpolated raw into a KV key. matched as a whole string.
_KV_KEY_GRAMMAR: Final = re.compile(r"^[-/_=.a-zA-Z0-9]+$")

#: the L2 value recording that a key is absent from every tier, followed by the write generation it
#: was recorded under. It opens with a NUL byte so no JSON-serialised row can equal or start with it.
_ABSENT_MARKER_PREFIX: Final = b"\x00threetears.collections.absent\x00"

#: the framework-owned L1 table holding negative-cache markers for every collection on a backend,
#: beside the collections' own tables -- the same arrangement as the write buffer's table. Recorded
#: absences live here and nowhere else: never in the shared L2 bucket, which has no bound a
#: per-table count could be kept under.
_ABSENT_MARKER_TABLE: Final = "collection_absent_markers"
_ABSENT_MARKER_METADATA: Final = MetaData()
Table(
    _ABSENT_MARKER_TABLE,
    _ABSENT_MARKER_METADATA,
    # keyed by the collection's table first, so a table's markers (the drop on a generation move, the cap) are read
    # by their key's prefix, never by a scan of every table's
    Column("table_name", String, primary_key=True),
    Column("key", String, primary_key=True),
    Column("generation", Text, nullable=False),
    # monotonic seconds: this row is never shared across processes, so the local clock is the
    # only one that ever reads it. The cover for writers that predate the write marks, until the
    # recorded-absence age is contracted; nothing expires a marker by it.
    Column("deadline", Float, nullable=False),
    info={
        L1_EVICTION_INFO: Declared(Policy.EVICTABLE, "a recorded absence; a miss asks L3 again and records it again")
    },
)


#: the most markers past its cap one write removes from a table (a lowered cap's excess goes over several writes)
_ABSENT_MARKER_TRIM: Final = 1_000

#: the keys one statement of a table-wide L1 drop reads (:meth:`BaseCollection._l1_keys`): a page of an in-process
#: table along its primary key, so no statement holds the whole table
L1_KEY_PAGE: Final = 1_000

#: the key a recorded absence is read by: its table, then its own key
_ABSENT_MARKER_PK: Final = ("table_name", "key")

#: the default count of recorded absences one table may hold in a pod's L1
#: (:attr:`BaseCollection.negative_cache_max_entries`).
_ABSENT_MARKER_MAX_ENTRIES: Final = 10_000
_GENERATION_WARNING_INTERVAL_SECONDS: Final = 60.0

#: the slow-path sites (:func:`threetears.observe.slow_path`, ``threetears_slow_path_total{site}``) of a read that
#: goes to L3 when a faster tier could have answered: a miss read from L3 because the table's write generation could
#: not be read (L2 down, or a change log the pod may not read), so no recorded absence may answer it; and a row
#: served from L3 because it holds a ``NUMERIC`` value an exact L1 cannot hold, so it is never kept in L1
SLOW_NO_GENERATION_L3_READ: Final = "base.no_generation_l3_read"
SLOW_NON_FINITE_NUMERIC_L3_READ: Final = "base.non_finite_numeric_l3_read"

#: full-jitter bound between compare-and-swap rounds, seconds. Without it the losers of a round
#: retry in lockstep and spend the whole budget on the same instant, which is exactly what a burst
#: against ONE key produces -- a credential-stuffing run against one account, or every replica
#: incrementing one counter. Matches the value the coordination primitives used.
_CAS_RETRY_BACKOFF_SECONDS: Final = 0.02

#: how often a swap is written over the order of before L2 was emptied, when other swaps of its row keep landing first.
_EARLIER_LIFE_ATTEMPTS: Final = 8

#: compare-and-swap rounds an L2-first save takes on its key before it reports the key contended.
_L2_FIRST_SWAP_ROUNDS: Final = 30

#: compare-and-swap rounds an advance of an L2-kept write generation takes before it gives up
_L2_GENERATION_CAS_ATTEMPTS: Final = 16


@dataclass(frozen=True, slots=True)
class CasMutation:
    """what :meth:`BaseCollection.l2_cas_mutate` did.

    :ivar action: ``"created"`` when no prior row existed in any tier, ``"updated"`` when one did,
        ``"deleted"``, or ``"noop"`` when the callback declined to write
    :ivar row: the row as written, or ``None`` for a delete or a noop
    """

    action: Literal["created", "updated", "deleted", "noop"]
    row: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class _AbsentMarker:
    """a decoded negative-cache marker.

    :ivar generation: the table's write generation when the absence was recorded
    """

    generation: str


@dataclass(frozen=True, slots=True)
class _L2Lookup:
    """what one L2 read found.

    :ivar row: a live row, or ``None``
    :ivar marker: an absent-marker, whatever its generation, or ``None``
    :ivar revision: whenever the key held no live row this read may answer with, the revision of
        its latest message -- a marker, an expired row, an undecodable entry, a deletion, a row the
        read does not trust, or ``0`` for a key with no message at all -- so a replacement written
        at it lands only if nothing has happened to the key since this read; ``None`` for a live
        row, or when L2 could not be read
    :ivar untrusted_row: whether the key held a live row this read did not trust, because the
        table was dropped in this process since the key was last read through from L3
    :ivar stale: whether the key held an entry no read may answer with and nothing else will
        remove -- an absent-marker an older release wrote, an expired row, or an undecodable entry
    """

    row: dict[str, Any] | None
    marker: _AbsentMarker | None
    revision: int | None
    untrusted_row: bool = False
    stale: bool = False


@dataclass(frozen=True, slots=True)
class _Bump:
    """what advancing a table's write generation for one commit came to.

    :ivar token: the generation the advance wrote, stamped on every row message of the commit;
        ``None`` when nothing was advanced, the advance failed, or the collection is not switched
        on and advanced only for its absence cache
    :ivar rows: how many row messages the advance covers; ``None`` without a token
    :ivar failure: why a generation that had to advance did not, for the caller to raise once the
        rest of its write path has run; ``None`` otherwise
    """

    token: str | None = None
    rows: int | None = None
    failure: GenerationUnavailableError | None = None


#: no advance was made and none was owed.
_NO_BUMP: Final = _Bump()


def _reach_kw(reach: WholeReach | None) -> dict[str, Any]:
    """a whole-table change's reach as :func:`~threetears.core.collections.generation.advance_for_write` takes it.

    :param reach: the reach, or None
    :ptype reach: WholeReach | None
    :return: its keywords; none for no reach
    :rtype: dict[str, Any]
    """
    if reach is None:
        return {}
    named: dict[str, Any] = {"prefixes": [dict(prefix) for prefix in reach.prefixes] or None, "reason": reach.reason}
    if reach.copy_prefixes:
        # only when named: the record's key prefixes dropped from the copy only (EpochChange.copy_prefixes)
        named["copy_prefixes"] = [dict(prefix) for prefix in reach.copy_prefixes]
    return named


def _unadvanced_absence_error(table_name: str) -> GenerationUnavailableError:
    """the failure of an advance that moved nothing, for a table whose absences trust its generation.

    :param table_name: the table
    :ptype table_name: str
    :return: the error the write path raises once it has run
    :rtype: GenerationUnavailableError
    """
    return GenerationUnavailableError(
        f"the write generation of {table_name!r} was not advanced after a committed write (the broker "
        f"advanced nothing for it); absences recorded under the unmoved generation would stay trusted"
    )


async def _completed[T](work: Awaitable[T]) -> T:
    """await ``work`` to its end, even when the waiter is cancelled, and answer what it answered; the cancel is
    raised after (:func:`_to_completion`, for work that answers something).

    :param work: the work, already running or about to
    :ptype work: Awaitable[T]
    :return: what it answered
    :rtype: T
    """
    answer: list[T] = []

    async def run() -> None:
        answer.append(await work)

    await _to_completion(run())
    return answer[0]


async def _to_completion(work: Awaitable[None]) -> None:
    """await ``work`` to its end, even when the waiter is cancelled; the cancel is raised after.

    An eviction that ran on the loop could not be cut short: nothing ran between its first statement
    and its last. One that awaits a thread could, and one cut short leaves L1 holding rows a commit
    replaced. So the waiter's cancels wait for ``work`` to finish, and the first is raised then; what
    ``work`` raised is raised in its place when it was not cancelled.

    :param work: the work, already running or about to
    :ptype work: Awaitable[None]
    :return: nothing
    :rtype: None
    """
    running = asyncio.ensure_future(work)
    waiter_cancelled = False
    while True:
        try:
            await asyncio.shield(running)
            break
        except asyncio.CancelledError:
            # the work itself cancelled, or done as the cancel landed: nothing is left to wait for
            if running.done():
                raise
            # NOSILENT: the waiter's cancel is held until the work has finished, then raised below
            waiter_cancelled = True
    if waiter_cancelled:
        raise asyncio.CancelledError


@dataclass(frozen=True, slots=True)
class _L2BeforeWrite:
    """L2's state for one key as a save read it, before its L3 write.

    :ivar fenced: whether the save's L2 write is conditional -- ``False`` when there is no L2
        bucket, or no L3 pool (L2 is then the source of truth, and its writes are last-writer-wins)
    :ivar revision: the revision of the key's latest message, a deletion included, or ``0`` for a
        key with no message; ``None`` when the save is unfenced or L2 could not be read
    """

    fenced: bool
    revision: int | None


class _NatsClientFromRegistry:
    """sentinel type for :data:`NATS_CLIENT_FROM_REGISTRY`."""

    __slots__ = ()


# default for the ``nats_client`` constructor argument: resolve the L2
# client from the registry (``CollectionRegistry.get_l2_client``), so
# ``registry.configure(l2_client=...)`` / ``bind_table(..., l2_client=...)``
# are effective wiring paths. distinguishes "argument omitted" from an
# explicit ``None`` (which keeps its historical meaning: L2 disabled for
# this collection regardless of registry state).
NATS_CLIENT_FROM_REGISTRY: Final = _NatsClientFromRegistry()


class NoL2:
    """the type of :data:`NO_L2`: a collection declared to run without L2 by design."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "NO_L2"


#: pass as ``nats_client`` to build a collection that has no L2 on purpose: L1 + L3 only, no KV
#: copy and no invalidation broadcast, whatever L2 client the registry offers. It differs from an
#: explicit ``None`` only in what it says: ``None`` reads as a client that should have been there,
#: and logs a one-shot WARNING on the first write that cannot broadcast; ``NO_L2`` is a decision,
#: logged once at INFO when the first collection of the table is built, and never warned about.
#: For tables nothing reads by key through a collection on another replica (a loader's layer
#: tables, a pod's report tables), where a KV copy of every row would cost a write and never be read.
NO_L2: Final = NoL2()


def _same_change(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """whether two copies of a row are of one change: the same ``date_updated``, however each tier spells it.

    :param one: a copy
    :ptype one: Mapping[str, Any]
    :param other: another
    :ptype other: Mapping[str, Any]
    :return: ``False`` too when either has no such time
    :rtype: bool
    """
    times = []
    for row in (one, other):
        at = row.get("date_updated")
        at = datetime.fromisoformat(at) if isinstance(at, str) else at
        if not isinstance(at, datetime):
            return False
        times.append(at if at.tzinfo is not None else at.replace(tzinfo=UTC))
    return times[0] == times[1]


class BaseCollection(ABC, Generic[EntityT]):
    """abstract base collection with three-tier caching (L1 -> L2 -> L3).

    :cvar primary_key_column: name of primary-key column (single-pk
        shape, ``str``) or tuple of column names in declared order
        (composite-pk shape, ``tuple[str, ...]``). part of the
        collection-entity contract (siblings read it during CAS and
        cache writes). subclasses override with their table's pk.
        :attr:`primary_key_columns` is the internal-use normalized
        tuple form; callers iterating pk columns MUST read that
        property rather than inspecting the attribute directly.
    :ivar l3_pool: the L3 durable-store handle for this collection. its
        concrete type depends on the configured backend (an **asyncpg pool**
        for the SQL backend; a git store for a git backend; ``None`` when the
        collection is configured without L3, e.g. unit tests using only L1+L2).
        for the **SQL backend** this is the public extension seam for ad-hoc
        SQL: subclasses and external callers (hub endpoints implementing keyset
        pagination, JOINs, bulk queries) may invoke ``await self.l3_pool.fetch(...)``
        / ``execute(...)`` / ``fetchrow(...)`` directly when the query cannot be
        expressed through the Collection API. prefer the collection methods
        (``get``, ``save_entity``, ``delete``, ``__getitem__``, ``__setitem__``)
        for standard CRUD; drop to a backend-specific handle only when no
        Collection method fits. the handle is shared across every collection
        bound to the same backend (resolved through :class:`CollectionRegistry`);
        callers MUST NOT call ``close()`` on it from a collection method or in
        any per-request flow -- its lifecycle is owned by the process that
        constructed the registry. ``None`` is a valid value: callers that need
        to operate without L3 must guard with ``if self.l3_pool is not None``
        rather than assuming presence.
    """

    primary_key_column: KeyColumn | KeyColumns = "id"

    #: Columns holding timestamps, declared rather than hand-rehydrated.
    #:
    #: The L2 JSON codec renders a ``datetime`` as an ISO string, so a row read through L2
    #: differs in TYPE from the identical row read through L1 or L3 unless something restores
    #: it. That asymmetry is cosmetic while the row is only read; it becomes a fault the moment
    #: one is written BACK, because an update fences on ``date_updated`` as an optimistic lock
    #: and a string bound against ``TIMESTAMPTZ`` fails at the asyncpg border.
    #:
    #: Declaring the columns rather than overriding :meth:`deserialize` is what stops this being
    #: solved once per collection. It had been solved three times, in three packages, with three
    #: different answers to what "rehydrate" means -- tuple versus frozenset, coerce versus pass
    #: through, raise versus preserve the string. Every collection now gets one answer, and gets
    #: it by naming its columns.
    #:
    #: A ``frozenset`` so a subclass can extend its parent's set with ``|`` rather than
    #: restating it, which is how a column gets silently dropped.
    datetime_columns: ClassVar[frozenset[str]] = frozenset()

    #: How long a recorded absence may live, or ``None`` to record none. At least one second.
    #:
    #: Without it, a lookup of a key nobody ever wrote misses L1 and L2 and reaches L3 every
    #: time -- which, for a denylist checked on every request ("is this token revoked?"), puts a
    #: database query behind nearly every call. Setting it records a full miss as an absent-marker
    #: in this pod's L1 -- never in L2 -- stamped with the table's write generation
    #: (:meth:`CollectionRegistry.set_generation_source`), read BEFORE the L3 lookup that found
    #: nothing. A marker answers only while its stamp is the table's current generation, and every
    #: committed write advances the generation, so a marker cannot outlive a write that landed
    #: after its L3 read -- whichever pod, principal, broadcast or clock was involved.
    #:
    #: The max age is the backstop, not the mechanism: it bounds a marker only when a write
    #: commits and then fails to advance the generation. It is the one age kept on a cache the
    #: generations invalidate, by the owner's rulings of 2026-10-13 and 2026-10-15: the write marks
    #: now advance a generation whose writer died between its commit and its advance, and the age
    #: stays only as cover for writers that predate them, until its contract date
    #: (docs/epoch-task-06-collection-generations-by-default.md, "The One Timer That Stays"). It
    #: bounds nothing's size: :attr:`negative_cache_max_entries` does, and a marker under a
    #: generation the table has moved past is dropped when a read sees the move. Opting in requires a generation source on
    #: the registry, refuses deferred L3 flushes (a write visible before its row lands would be
    #: hidden by a marker recorded in between), and refuses subscript writes (fire-and-forget
    #: cannot report a generation it failed to advance).
    #:
    #: An absent-marker an older release left in L2 is never trusted: it is read as no row, and a
    #: miss L3 confirms deletes it at the revision read.
    #:
    #: **Wiring.** Without an L3 pool the opt-in is inert -- there is no durable tier for an
    #: absence to be an absence OF. With an L3 pool it is live whether or not an L2 client is
    #: wired, deliberately: a writer that has L3 and no L2 must still advance the generation,
    #: because the absences it has to invalidate were recorded by OTHER pods. So
    #: construction still requires a generation source there, and still refuses the write shapes
    #: above.
    negative_cache_max_age: ClassVar[timedelta | None] = None

    #: How many recorded absences this table may hold in a pod's L1. Recording one more drops the
    #: oldest, so a flood of distinct keys -- a denylist checks a new one per token -- costs at
    #: most this many rows, by count and never by time. Only meaningful with
    #: :attr:`negative_cache_max_age` set; must be at least one.
    negative_cache_max_entries: ClassVar[int] = _ABSENT_MARKER_MAX_ENTRIES

    #: The column holding each row's expiry time, or ``None`` for rows that never expire.
    #:
    #: A row whose expiry has passed is absent to every read that answers "does this exist" --
    #: ``get``, ``ensure``, ``collection[id]`` -- at L1, L2 and L3, so correctness never depends on
    #: anything sweeping it; deleting expired rows is table-size hygiene only. A ``None`` value in
    #: the column means that row does not expire. Must be one of :attr:`datetime_columns`, so an
    #: L2 read decodes it or reports the entry corrupt rather than failing mid-comparison.
    expires_at_column: ClassVar[str | None] = None

    #: How this collection's L3 writes land: ``"synchronous"`` before the write returns,
    #: ``"write_behind"`` through the write buffer, or ``None`` to follow the process-wide
    #: ``collection_flush`` strategy and table list.
    #:
    #: Declared on the collection because the right answer is a property of the data, not of the
    #: deployment: an attempt counter can lose one flush interval of increments to a broker wipe
    #: coinciding with a writer crash and nobody is harmed, while a revocation cannot lose one.
    #: ``"write_behind"`` requires a write buffer at construction.
    l3_write_policy: ClassVar[Literal["synchronous", "write_behind"] | None] = None

    #: Whether every committed write to this collection's table advances the table's write
    #: generation (:mod:`threetears.core.collections.generation`).
    #:
    #: - :data:`~threetears.core.collections.generation.WRITE_GENERATION` switches the table on.
    #:   Every write path then advances the generation once per commit -- one save, one delete,
    #:   one won compare-and-swap, one flush of the write buffer, one settled caller transaction,
    #:   one :meth:`bypassing_write` -- never once per row, and every row message of that commit
    #:   names the generation and how many rows the advance covered. A pod following the table
    #:   can then tell that it missed a broadcast. It takes a generation source on the registry
    #:   (:meth:`CollectionRegistry.set_generation_source`); without one nothing can be advanced,
    #:   and the collection writes as an undeclared one does.
    #: - :class:`~threetears.core.collections.generation.NoWriteGeneration` is the reasoned
    #:   opt-out, for a table that shares a cache across pods and is written too often to advance
    #:   a generation per commit. It cannot be combined with :attr:`negative_cache_max_age`,
    #:   which is a generation's first user.
    #: - :data:`~threetears.core.collections.generation.L2_WRITE_GENERATION` is for a table kept in
    #:   L2 alone, which no L3 commit writes and so no broker advances: its generation is a key in
    #:   L2 beside its rows, under the owner's scope, advanced by every write that changes a row (a
    #:   won compare-and-swap, a delete, an eviction) with no generation source on the registry.
    #:   Every registry holding the collection follows it, and
    #:   :meth:`CollectionRegistry.catch_up_l2_generations` judges the marks. It cannot be combined
    #:   with :attr:`negative_cache_max_age`, whose generation is the registry's source.
    #: - :data:`~threetears.core.collections.generation.WRITE_GENERATION_UNDECLARED`, the default
    #:   in this release, changes nothing: the collection advances a generation only where
    #:   absence caching already made it (:meth:`save_entity`, :meth:`l2_cas_mutate`).
    #:
    #: A collection built with :data:`NO_L2` advances nothing whatever it declares: it shares no
    #: cache with any other pod. An explicit ``nats_client=None`` is not that, and a switched-on
    #: collection built that way still advances -- the caches to invalidate are other pods'.
    #:
    #: One table has one generation, so every collection class for a table declares the same
    #: thing; a registry refuses to hold two that disagree.
    write_generation: ClassVar[WriteGenerationDeclaration] = WRITE_GENERATION_UNDECLARED

    #: Columns whose values ride on every row message this collection publishes, beyond the
    #: primary key (:attr:`CacheInvalidationMessage.columns`).
    #:
    #: A row message names the primary key, which is enough to evict the row. A cache DERIVED
    #: from the table is often keyed by something else: a membership row's key is its own id,
    #: and what a per-person access cache needs is the member it names. Declaring those columns
    #: here puts their values on the message, taken from the row the write saw -- the row being
    #: deleted, for a delete, which is read before it goes -- so a receiver needs no read to know
    #: what the row was. A write that saw no row (an eviction naming only a key) carries none.
    invalidation_columns: ClassVar[tuple[str, ...]] = ()

    #: which tenant this table's change records belong to (:mod:`threetears.core.tenancy`):
    #: an agent-schema table's schema, a platform table's declared tenant column, or none (platform-wide,
    #: with its reason). A tenant column joins :attr:`invalidation_columns`, so every record and change
    #: note carries it. Undeclared, records go on ``_all`` and the collection census lists the table. A class over a
    #: ``TableSchema`` reads it from there; one that also names its own is refused unless the two key the table alike
    #: (:class:`~threetears.core.exceptions.SplitTenancyError`).
    tenancy: ClassVar[Tenancy] = TENANCY_UNDECLARED

    #: Each foreign key that points at this table with ``ON DELETE CASCADE`` or ``ON DELETE SET
    #: NULL``. The database rewrites those rows where no collection sees it, and nothing in L1
    #: ages, so :meth:`delete` reads the rows each one will reach before deleting and invalidates
    #: them through their own collections after (:mod:`~threetears.core.collections.delete_cascade`).
    delete_cascades: ClassVar[tuple[DeleteCascade, ...]] = ()

    #: Each foreign key that points at this table with ``ON DELETE RESTRICT`` or ``NO ACTION``. A stamped table's
    #: delete marks its row gone (an ``UPDATE``), so the database's guard never runs: :meth:`delete` refuses itself
    #: while a child table holds live rows naming the row
    #: (:func:`~threetears.core.collections.delete_cascade.refuse_restricted_delete`).
    delete_restricts: ClassVar[tuple[DeleteRestrict, ...]] = ()

    #: Whether this collection keeps a copy of its rows in the process's L1. ``False`` declares a
    #: collection that caches nowhere in L1 -- one whose rows are read from L2 every time, such as
    #: a cache of computed answers each replica's caller keeps in memory itself -- so it takes no
    #: L1 backend whatever the registry offers, the way :data:`NO_L2` declares the absence of L2.
    caches_in_l1: ClassVar[bool] = True

    #: Whether this collection commits its writes in NATS first (:mod:`~threetears.core.collections.l2_first`).
    #:
    #: ``None``, the default, writes L3 first and caches the committed row. An
    #: :class:`~threetears.core.collections.l2_first.L2First` commits a write by landing the row in L2
    #: and its epoch's record (naming the key) in the epoch change log; L3 is made to match from L2,
    #: by the writer before it returns (``wait_for_l3``, the default) or by the saver after. A pod
    #: never reads L3 for it: while L2 holds the table complete an L2 miss is an absence, and while it
    #: does not, a lookup raises :class:`~threetears.core.collections.l2_first.L2LostError` until the
    #: refiller has put L2 back. Without an L2 client the collection writes straight to L3, as any does.
    #:
    #: It switches the table on (:attr:`write_generation`), and cannot cache absences, keep its
    #: generation in L2, opt out of a generation, defer its L3 writes, or (when it does not wait)
    #: declare :attr:`delete_cascades`, whose rows the database rewrites only when the saver deletes.
    l2_first: ClassVar[L2First | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """refuse, at class definition, a declaration that cannot work.

        :param kwargs: forwarded to :func:`object.__init_subclass__`
        :ptype kwargs: Any
        :return: None
        :rtype: None
        :raises TypeError: when :attr:`expires_at_column` is not a declared datetime column, or
            :attr:`negative_cache_max_age` is under one second, or
            :attr:`negative_cache_max_entries` is under one, or :attr:`write_generation` is not
            one of the three declarations, or opts out while :attr:`negative_cache_max_age` is
            set, or :attr:`invalidation_columns` is not a tuple of column names
        :raises SplitTenancyError: when :attr:`tenancy` and its ``TableSchema``'s would key the table's changes two
            ways (:func:`_refuse_split_tenancy`)
        """
        super().__init_subclass__(**kwargs)
        # the switch is the table's declaration (TableSchema.write_generation): a class over a
        # declaring schema carries its declaration, so every reader of ``write_generation`` -- this release's
        # and one before it -- sees what the schema says. A class that caches absences keeps that
        # path; its table is switched on through the absence cache already.
        schema = getattr(cls, "schema", None)
        described = getattr(schema, "write_generation", None)
        if (
            isinstance(described, WriteGeneration | L2WriteGeneration | NoWriteGeneration)
            and cls.negative_cache_max_age is None
            and isinstance(cls.write_generation, UndeclaredWriteGeneration)
        ):
            # whichever the schema declares -- switched on, kept in L2, or opted out with its reason
            cls.write_generation = described
        declared_tenancy = getattr(schema, "tenancy", None)
        if isinstance(declared_tenancy, Tenancy) and cls.tenancy.kind == "undeclared":
            # one declaration: the class reads its schema's, as it reads write_generation
            cls.tenancy = declared_tenancy
        if not isinstance(cls.tenancy, Tenancy):
            raise TypeError(f"{cls.__name__}.tenancy must be a Tenancy; got {cls.tenancy!r}")
        if isinstance(declared_tenancy, Tenancy):
            _refuse_split_tenancy(
                cls.__name__,
                str(getattr(schema, "name", "?")),
                cls.tenancy,
                declared_tenancy,
                carries_epoch=getattr(schema, "row_epoch", None) is not None,
            )
        schema_columns = getattr(schema, "invalidation_columns", ())
        if isinstance(schema_columns, tuple) and isinstance(cls.invalidation_columns, tuple):
            if getattr(schema, "row_epoch", None) is not None:
                # a table carrying an epoch is restored from its own rows by the declaration its DDL writes, which
                # reads the schema alone: a column only the class names would be missing from every restored record
                # and every epoch-range read, a coarser eviction than its notes gave (Pace 2026-11-25)
                unnamed = [
                    column
                    for column in cls.invalidation_columns
                    if column not in schema_columns and column != cls.tenancy.column
                ]
                if unnamed:
                    raise TypeError(
                        f"{cls.__name__} declares invalidation_columns {unnamed!r} its schema "
                        f"{getattr(schema, 'name', '?')!r} does not: a table carrying an epoch names them on its "
                        f"TableSchema (invalidation_columns=...), so its restore declaration carries them"
                    )
            # the schema's declared invalidation columns ride with every changed row, as the class's own do
            cls.invalidation_columns = tuple(dict.fromkeys((*cls.invalidation_columns, *schema_columns)))
        if cls.tenancy.column is not None and cls.tenancy.column not in cls.invalidation_columns:
            # the tenant column rides with every changed row, so its record and its note name the tenant
            cls.invalidation_columns = (*cls.invalidation_columns, cls.tenancy.column)
        if not isinstance(
            cls.write_generation, WriteGeneration | L2WriteGeneration | NoWriteGeneration | UndeclaredWriteGeneration
        ):
            raise TypeError(
                f"{cls.__name__}.write_generation must be WRITE_GENERATION, L2_WRITE_GENERATION, a "
                f"NoWriteGeneration(reason=...) or WRITE_GENERATION_UNDECLARED; got {cls.write_generation!r}"
            )
        if cls.negative_cache_max_age is not None and isinstance(cls.write_generation, L2WriteGeneration):
            raise TypeError(
                f"{cls.__name__} caches absences (negative_cache_max_age) and keeps its write generation in "
                f"L2: a recorded absence is stamped with the registry source's generation, which no write "
                f"to this table advances"
            )
        if cls.negative_cache_max_age is not None and isinstance(cls.write_generation, NoWriteGeneration):
            raise TypeError(
                f"{cls.__name__} caches absences (negative_cache_max_age) and opts out of a write "
                f"generation: a recorded absence stops answering only because every committed write "
                f"advances the generation, so a table that advances none cannot cache absences"
            )
        if not isinstance(cls.invalidation_columns, tuple) or not all(
            isinstance(column, str) and column for column in cls.invalidation_columns
        ):
            raise TypeError(
                f"{cls.__name__}.invalidation_columns must be a tuple of column names; got {cls.invalidation_columns!r}"
            )
        if cls.expires_at_column is not None and cls.expires_at_column not in cls.datetime_columns:
            raise TypeError(
                f"{cls.__name__}.expires_at_column {cls.expires_at_column!r} must be one of its "
                f"datetime_columns, so every tier reads it back as a time"
            )
        if cls.negative_cache_max_age is not None and cls.negative_cache_max_age < timedelta(seconds=1):
            raise TypeError(
                f"{cls.__name__}.negative_cache_max_age must be at least one second, the finest "
                f"server-side lifetime an L2 entry can carry; got {cls.negative_cache_max_age}"
            )
        if cls.negative_cache_max_entries < 1:
            raise TypeError(
                f"{cls.__name__}.negative_cache_max_entries must be at least 1, or no absence could be "
                f"recorded; got {cls.negative_cache_max_entries}"
            )
        if cls.l2_first is not None:
            cls._refuse_unsound_l2_first()
            note_l2_first_class(cls)
        if isinstance(cls.write_generation, WriteGeneration) or cls.negative_cache_max_age is not None:
            note_generation_class(cls)
        if cls.tenancy.kind != "undeclared":
            note_tenancy_class(cls)
        if isinstance(getattr(getattr(cls, "schema", None), "name", None), str):
            note_schema_class(cls)

    @classmethod
    def _refuse_unsound_l2_first(cls) -> None:
        """refuse, at class definition, an L2-first declaration another declaration contradicts.

        :return: nothing
        :rtype: None
        :raises TypeError: when :attr:`l2_first` is not an ``L2First``, or the class caches absences,
            keeps its generation in L2, opts out of one, defers its L3 writes, or does not wait for L3
            and declares delete cascades
        """
        declared = cls.l2_first
        if not isinstance(declared, L2First):
            raise TypeError(f"{cls.__name__}.l2_first must be an L2First or None; got {declared!r}")
        if cls.negative_cache_max_age is not None:
            raise TypeError(
                f"{cls.__name__} commits L2-first and caches absences: an L2-first table's L2 is complete, so a "
                f"miss there is already the absence, and a recorded one could only go stale"
            )
        if isinstance(cls.write_generation, L2WriteGeneration | NoWriteGeneration):
            raise TypeError(
                f"{cls.__name__} commits L2-first, which is an advance of its table's epoch per write; it cannot "
                f"declare {cls.write_generation!r}"
            )
        if cls.l3_write_policy == "write_behind":
            raise TypeError(
                f"{cls.__name__} commits L2-first, where the saver already writes L3 behind L2; drop "
                f"l3_write_policy='write_behind' and declare L2First(wait_for_l3=False) instead"
            )
        if not declared.wait_for_l3 and cls.delete_cascades:
            raise TypeError(
                f"{cls.__name__} does not wait for L3 and declares delete cascades: the database rewrites the "
                f"cascaded rows when the saver deletes, after the write has returned, where nothing announces them"
            )
        if isinstance(cls.write_generation, UndeclaredWriteGeneration):
            cls.write_generation = WRITE_GENERATION

    # datasource-task-06 DS-06-04: per-concrete-class memo of table
    # names that have already emitted the "nats_client missing"
    # warning, so a busy write path logs the wiring gap once rather
    # than per-write. each subclass gets its own set via the
    # ``type(self)._missing_nats_warned_tables = ...`` assignment in
    # :meth:`_warn_missing_nats_client_once`; declared here so the
    # attribute is typed + present on the base.
    _missing_nats_warned_tables: ClassVar[frozenset[str]] = frozenset()
    #: tables whose "runs without L2 by design" INFO line has been logged, once per process; replaced whole
    _no_l2_announced_tables: ClassVar[frozenset[str]] = frozenset()

    #: this process's L1 for the table, as the registry bound it; ``None`` when it caches nowhere
    _l1: Any
    #: called with a row's key whenever the row changes in, or leaves, this collection's L1; replaced whole
    _l1_change_listeners: tuple[Callable[[Any], None], ...]

    def __init__(
        self,
        registry: CollectionRegistry,
        config: CoreConfig,
        nats_client: KvPublisher | _NatsClientFromRegistry | NoL2 | None = NATS_CLIENT_FROM_REGISTRY,
        write_buffer: WriteBuffer | None = None,
    ) -> None:
        self._registry = registry
        self._config = config
        # L2 resolution mirrors L1/L3: when the argument is omitted, the
        # registry is the wiring path (``configure(l2_client=...)`` /
        # ``bind_table``). an explicit client always wins; an explicit
        # ``None`` disables L2 for this collection, and ``NO_L2`` disables it
        # as a declared decision rather than a client that went missing.
        self._no_l2_by_design = isinstance(nats_client, NoL2)
        if isinstance(nats_client, _NatsClientFromRegistry):
            self._nats_client: KvPublisher | None = registry.get_l2_client(self.table_name)
        elif isinstance(nats_client, NoL2):
            self._nats_client = None
            self._announce_no_l2_once()
        else:
            self._nats_client = nats_client
        self._kv: KvBucketLike | None = None
        # the bucket's creation time as last read from the server, with the handle it was read on:
        # read before every ordered swap, where a stale value can only be too LOW (a recreated
        # stream is younger) -- which the won swap's fresh re-read corrects and refreshes, and the
        # regressed-epoch refusal re-reads before raising. Saves one STREAM.INFO per swap.
        self._l2_epoch_read: tuple[KvBucketLike, datetime] | None = None
        self._write_buffer = write_buffer
        self._flush_strategy = FlushStrategy(config.collection_flush)
        self._flush_tables = frozenset(t.strip() for t in config.collection_flush_tables.split(",") if t.strip())
        # Resolve L1 and L3 from registry
        self._l1 = registry.get_l1_backend(self.table_name) if type(self).caches_in_l1 else None
        self._l1_change_listeners = ()
        self.l3_pool = registry.get_l3_pool(self.table_name)
        # the generation this pod last saw its table's markers under; a read that sees another
        # drops every marker recorded under an older one
        self._marker_generation: str | None = None
        self._last_generation_warning: float | None = None
        #: this process's advances of an L2-kept write generation take turns (_advance_l2_generation)
        self._l2_generation_lock = asyncio.Lock()
        self._refuse_unsound_negative_cache()
        self._refuse_an_unnamed_schema()
        self._refuse_evicting_unwritten_rows()
        if self.l2_first is not None and self._nats_client is not None and self.l3_pool is None:
            raise ValueError(
                f"{type(self).__name__} commits L2-first and has no L3 to save to: wire an L3 pool, or "
                f"declare l2_first=None for a collection whose store is L2 itself"
            )
        if self._negative_cache_active and self._l1 is not None:
            self._l1.initialize(_ABSENT_MARKER_METADATA)
        # Auto-register
        registry.register(self)

    def _refuse_evicting_unwritten_rows(self) -> None:
        """refuse a collection that defers its L3 writes over an L1 table declared ``EVICTABLE``.

        A deferred write lives in L1 (and L2) until the flush lands it in L3: evicting its row would make the next
        read fall through to L3 and answer the value before the write (Pace's stale-OK-missing-P0 rule, read as
        "never a wrong answer"). Such a table is ``KEEP``. Checked here when the table declared its policy where it
        is declared (``TableSchema(l1_eviction=...)``), and again on the first L1 use (:meth:`_l1_holding_table`)
        for a table declared through ``Table.info``.

        :return: nothing
        :rtype: None
        :raises TypeError: when the table is ``EVICTABLE`` and this collection defers its L3 writes
        """
        if self._l1 is None or not self._declares_deferred_l3_writes:
            return
        policy = policies_declared(Tier.L1).get(self.table_name)
        if policy is not None and policy.policy is Policy.EVICTABLE:
            raise TypeError(
                f"{type(self).__name__} defers its L3 writes, and its L1 table {self.table_name!r} is declared "
                f"EVICTABLE ({policy.why}): an evicted row would answer the value before its write. Declare it KEEP"
            )

    def _refuse_unsound_negative_cache(self) -> None:
        """refuse, at construction, a negative-caching collection whose wiring would let a marker lie.

        :return: None
        :rtype: None
        :raises ValueError: when this collection opts into negative caching with an L3 pool but the
            registry carries no generation source, or the table's L3 writes are deferred -- with
            or without an L2 client, because a writer without one must still advance the generation
            other pods' absences are stamped with
        """
        if self.l3_write_policy == "write_behind" and self.l3_pool is not None and self._write_buffer is None:
            raise ValueError(
                f"{type(self).__name__} declares l3_write_policy='write_behind' but was constructed with "
                f"no write buffer, so its L3 writes would have nowhere to wait"
            )
        if not self._negative_cache_writes_advance:
            return
        if self._registry.readable_generation_source is None:
            raise ValueError(
                f"{type(self).__name__} opts into negative caching but its registry has no generation "
                f"source it can read: nothing could invalidate a recorded absence when a write lands. "
                f"wire registry.set_generation_source(...) with a source that reads before "
                f"constructing it"
            )
        if self._declares_deferred_l3_writes:
            raise ValueError(
                f"{type(self).__name__} opts into negative caching but {self.table_name!r} defers its L3 "
                f"writes: a reader between the L2 write and the buffered flush would record the row "
                f"absent under the generation that write already advanced"
            )

    @property
    def registry(self) -> CollectionRegistry | None:
        """the registry this collection was constructed with, or ``None`` for one built without one.

        public so a subclass in another package can reach the registry's shared services -- the
        pod's scan cache, above all -- without binding to this class's private slot. ``None`` for an
        instance that never ran :meth:`__init__` (a bare one a test builds to drive SQL alone):
        callers treat the registry's services as an optimisation and still serve without it.

        :return: the registry, or ``None``
        :rtype: CollectionRegistry | None
        """
        result: CollectionRegistry | None = getattr(self, "_registry", None)
        return result

    @property
    def broadcasts_invalidations(self) -> bool:
        """whether this collection's evictions reach other replicas.

        ``False`` when it was built with no NATS client: a write or eviction then drops the key on
        this replica only, and every other replica keeps serving the row it cached. A host that
        runs shared work over a collection -- a tick under a cross-pod lock -- checks this to refuse
        a collection wired without the bus rather than let it evict locally in silence.

        :return: ``True`` when the collection holds a NATS client to broadcast through
        :rtype: bool
        """
        return self._nats_client is not None

    @property
    def l3_pool(self) -> L3Backend | None:
        """this collection's L3, read as the raw-SQL surface (see the class's ``l3_pool`` ivar).

        Held as it was given (the setter). What the registry resolves is a ``SqlL3Backend`` or another
        :class:`~threetears.core.backends.protocol.DurableStore`; a raw pool assigned directly stays
        raw, and the schema-backed CRUD wraps it on first use.

        :return: the L3 held, or ``None`` when the collection has none
        :rtype: L3Backend | None
        """
        return cast("L3Backend | None", self._l3_pool)

    @l3_pool.setter
    def l3_pool(self, pool: L3PoolLike | None) -> None:
        """hold ``pool`` as this collection's L3, unchanged.

        WHY a property: the registry hands a resolved backend, while a subclass or a test harness
        assigns a raw asyncpg-shaped pool or a ``DurableStore`` straight here, and both run. The
        setter states that wider type; the getter the raw-SQL surface callers reach for.

        :param pool: a ``DurableStore``, a raw asyncpg-shaped pool, or ``None``
        :ptype pool: L3PoolLike | None
        :return: nothing
        :rtype: None
        """
        self._l3_pool: L3PoolLike | None = pool

    @property
    def required_l3_pool(self) -> L3Backend:
        """:attr:`l3_pool`, or a clear failure saying why it had to be there.

        For the raw-SQL escape hatch. :attr:`l3_pool` is legitimately ``None`` -- a
        collection can be configured on L1+L2 alone -- so every ad-hoc query has to
        establish that it is not, and the documented instruction is to guard rather than
        assume. In practice the guard was routinely skipped, because ``await
        self.l3_pool.fetch(...)`` reads fine and only fails when someone actually
        constructs the collection without L3. What they then get is
        ``AttributeError: 'NoneType' object has no attribute 'fetch'`` from inside a query
        method, which says nothing about the real mistake.

        A query written in SQL cannot degrade to "no L3" in any meaningful way, so the
        honest behaviour is to fail immediately and say what is missing. Use this wherever
        the query genuinely requires the backend; keep ``if self.l3_pool is not None`` for
        the callers that have a real fallback.

        :return: the L3 backend handle, guaranteed non-``None``
        :rtype: L3Backend
        :raises RuntimeError: when this collection has no L3 backend configured
        """
        if self.l3_pool is None:
            raise RuntimeError(
                f"{type(self).__name__} (table {self.table_name!r}) needs an L3 backend for this "
                "query, but none is configured. Raw SQL has no meaningful L1/L2-only fallback -- "
                "either configure an L3 pool on the CollectionRegistry, or call a Collection API "
                "method that can serve from cache instead."
            )
        return self.l3_pool

    @property
    @abstractmethod
    def table_name(self) -> str:
        """Return the database table name for this collection."""
        ...

    @property
    @abstractmethod
    def entity_class(self) -> type[EntityT]:
        """Return the entity class for this collection."""
        ...

    @property
    def primary_key_columns(self) -> KeyColumns:
        """normalize :attr:`primary_key_column` to tuple form.

        single-pk subclasses declare ``primary_key_column = "foo"`` and
        read ``("foo",)`` here; composite-pk subclasses declare
        ``primary_key_column = ("a", "b")`` and read the same tuple.
        every internal caller iterating pk columns uses this property.

        :return: tuple of pk column names in declared order
        :rtype: tuple[str, ...]
        """
        if isinstance(self.primary_key_column, tuple):
            return self.primary_key_column
        return (self.primary_key_column,)

    def normalize_pk(self, entity_id: Any) -> tuple[Any, ...]:
        """normalize caller-supplied id to tuple of pk values.

        single-pk collections accept either ``value`` or ``(value,)``
        and return ``(value,)``; composite-pk collections MUST receive
        a tuple of length matching :attr:`primary_key_columns`. a
        non-tuple input is wrapped in a 1-tuple.

        :param entity_id: pk value (single-pk) or tuple of pk values
            (composite-pk)
        :ptype entity_id: Any
        :return: tuple of pk values matching
            :attr:`primary_key_columns` length
        :rtype: tuple[Any, ...]
        :raises ValueError: if tuple length does not match
            :attr:`primary_key_columns`
        """
        if isinstance(entity_id, tuple):
            values = entity_id
        else:
            values = (entity_id,)
        pk_cols = self.primary_key_columns
        if len(values) != len(pk_cols):
            raise ValueError(
                f"{self.table_name}: primary key arity mismatch: "
                f"got {len(values)} value(s) for {len(pk_cols)} column(s) {pk_cols}"
            )
        return values

    @abstractmethod
    async def fetch_from_store(self, entity_id: Any) -> dict[str, Any] | None:
        """fetch one entity's row from the L3 durable tier, keyed by pk.

        public extension point — the L3 backend is **pluggable** (storage-
        agnostic): the SQL backend issues a SELECT, a git backend reads the
        entity's file, an in-memory backend reads a dict — the framework only
        requires a row dict on hit / ``None`` on miss. invoked on an L1+L2 miss
        via :meth:`_pull_through` and on :meth:`reload_entity`. callers needing
        a direct-to-L3 read without cache side-effects may invoke it directly;
        prefer :meth:`ensure` or :meth:`get` for the normal three-tier path.

        :param entity_id: pk value (single-pk) or tuple of pk values
            (composite-pk). composite-pk backends MUST accept the tuple shape;
            single-pk backends accept the scalar shape.
        :ptype entity_id: Any
        :return: row dict on hit, ``None`` on miss
        :rtype: dict[str, Any] | None
        """
        ...

    async def fetch_from_store_in_transaction(self, entity_id: Any, *, conn: Any) -> dict[str, Any] | None:
        """fetch one entity's row as a caller's open transaction sees it, its own uncommitted writes included.

        Public extension point, paired with :meth:`fetch_from_store`. A save that joins a caller's
        transaction (``save_entity(entity, conn=conn)``) and leaves columns for the database to
        decide (:meth:`columns_decided_by_store`) reads its row back through this, over ``conn``,
        so the saving handle holds the row L3 holds inside that transaction, not the row as sent.
        Nothing is cached from it: the caches take the row only once the transaction has ended
        (:class:`~threetears.core.collections.caller_transaction.CallerTransaction`).

        The default reads nothing and answers ``None``, and the handle keeps the row as sent: a
        backend that can read on the caller's connection says so by overriding this.
        :class:`~threetears.core.collections.schema_backed.SchemaBackedCollection` does, through
        its durable store.

        :param entity_id: pk value (single-pk) or tuple of pk values (composite-pk)
        :ptype entity_id: Any
        :param conn: the caller's connection, with its transaction open
        :ptype conn: Any
        :return: row dict on hit; ``None`` on miss, or when this collection cannot read on ``conn``
        :rtype: dict[str, Any] | None
        """
        del entity_id, conn
        return None

    async def fetch_from_store_with_tier(self, entity_id: Any) -> tuple[dict[str, Any] | None, ReadTier]:
        """the read a pull-through makes past L2, and the tier that answered it, for the tier counts.

        :meth:`fetch_from_store` reads the store, so the store answers: L3, a row found or not. A
        collection whose store read can be answered by a shared cache instead -- a derived value a
        peer already put in L2 -- says so by overriding this.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: what :meth:`fetch_from_store` returned, and :attr:`ReadTier.L3`
        :rtype: tuple[dict[str, Any] | None, ReadTier]
        """
        return await self.fetch_from_store(entity_id), ReadTier.L3

    @abstractmethod
    async def save_to_store(
        self,
        data: dict[str, Any],
        original_timestamp: datetime | None = None,
        *,
        conn: Any = None,
    ) -> int:
        """persist one entity's row to the L3 durable tier.

        public extension point — the L3 backend is **pluggable** (storage-
        agnostic): the SQL backend issues an upsert, a git backend writes +
        stages the entity's file, an in-memory backend writes a dict. invoked
        on every non-deferred :meth:`save_entity` and from :meth:`persist_to_store`
        during write-buffer flush.

        :param data: row data keyed by column name; pk columns named in
            :attr:`primary_key_columns` MUST be present
        :ptype data: dict[str, Any]
        :param original_timestamp: pre-modification ``date_updated``
            for optimistic-lock validation, ``None`` for inserts. a
            non-``None`` value means the row was read as existing, so a
            backend MUST write it update-only: a row deleted since the read
            answers 0, never a re-insert
        :ptype original_timestamp: datetime | None
        :param conn: optional **backend-specific transaction handle** (e.g. an
            asyncpg connection for the SQL backend) that overrides
            :attr:`l3_pool` for this single write, so it commits atomically
            with whatever other operations the caller already issued on the
            same transaction. ``None`` uses the collection's own L3 store.
            backends MUST honor this so the framework's transactional
            save_entity path stays atomic.
        :ptype conn: Any
        :return: rows affected (0 on optimistic-lock failure or a row deleted
            since it was read, 1 on success)
        :rtype: int
        """
        ...

    @property
    def emits_cas_fence(self) -> bool:
        """whether EVERY L3 write this collection generates carries a CAS fence.

        ``False`` by default, and for the ordinary collection it is the truth:
        a save with ``original_timestamp=None`` is written unfenced, so a
        ``save_to_store`` returning 0 means the backend chose not to write
        (``ON CONFLICT DO NOTHING``, a no-op update) rather than "another
        writer beat me".

        a collection that fences unconditionally --
        :class:`~threetears.core.collections.schema_backed.SchemaBackedCollection`
        over a ``TableSchema(cas_null_safe=True)`` -- overrides this to ``True``.
        the framework then knows a 0 rowcount is a LOST RACE on every write
        path, including the fire-and-forget ones that have no caller left to
        return it to, and says so in the log instead of dropping it silently.

        :return: whether a 0 rowcount from :meth:`save_to_store` always means
            "lost the race"
        :rtype: bool
        """
        return False

    def complete_written_row(self, data: dict[str, Any]) -> dict[str, Any]:
        """``data`` with every column a write that reaches L1 and L2 before L3 can name for itself, filled in.

        Public extension point, paired with :meth:`columns_decided_by_store`, and consulted only
        by such a write (write-behind, :meth:`l2_cas_mutate` on a collection with an L3 pool,
        through :meth:`_write_ahead_row`). It has no committed row to read back, so a column its
        row leaves out would be one the database decides, and the write refused. Where the
        collection can give such a column a value of its own -- ``NULL``, for a nullable column
        with no default -- the completed row is what every tier caches AND what L3 is sent, so the
        write stores exactly the row cached. A synchronous write is never completed: it sends the
        row as given, and an update keeps the stored value of a column the row leaves out, which
        the read back (:meth:`columns_decided_by_store`) puts in the caches.

        The default completes nothing. :class:`~threetears.core.collections.schema_backed
        .SchemaBackedCollection` completes from its declared columns when it writes through its
        generated SQL.

        :param data: the row as the write sends it, stamped
        :ptype data: dict[str, Any]
        :return: the row with every column of known stored value present; ``data`` itself when
            there is none to add
        :rtype: dict[str, Any]
        """
        return data

    def columns_decided_by_store(self, data: dict[str, Any]) -> tuple[str, ...]:
        """the columns whose stored value writing ``data`` leaves to the database, not to ``data``.

        Public extension point. A write may leave columns for the database to decide: a server
        default for a column it does not name, the stored value an update keeps for a column it
        leaves out. The row the write sent is then not the row L3 holds, and a tier that cached
        it would serve a row missing those columns -- on every replica reading L2, for as long as
        the entry lives. A non-empty answer says so, and the framework acts on it at every write:

        - a synchronous write (:meth:`save_entity`, an assignment) reads the row back from L3 once
          it commits, and caches that;
        - a write that reaches L1 and L2 before L3 (write-behind, :meth:`l2_cas_mutate` on a
          collection with an L3 pool) has nothing to read back yet, so it is refused before any
          tier takes it.

        The default answers none: a collection that declares no columns writes the row it is
        given. :class:`~threetears.core.collections.schema_backed.SchemaBackedCollection` answers
        from its declared columns. Never consulted on a collection with no L3 pool, whose L1 and
        L2 are the record and fill nothing in.

        :param data: the row as the write sends it, stamped
        :ptype data: dict[str, Any]
        :return: the names of the columns the database decides, in declared order; empty when
            ``data`` is the row L3 holds after the write
        :rtype: tuple[str, ...]
        """
        return ()

    def _write_ahead_row(self, data: dict[str, Any]) -> dict[str, Any]:
        """the row a write that reaches L1 and L2 before L3 caches, refused when the database decides any of it.

        Such a write has no committed row to read back when it is cached, so the tiers would hold
        the row as sent until it expired: missing the columns the database filled in, on every
        replica reading L2. A collection with no L3 pool is the record itself and caches ``data``.

        :param data: the row as the write sends it, stamped
        :ptype data: dict[str, Any]
        :return: the row completed by :meth:`complete_written_row`, or ``data`` with no L3 pool
        :rtype: dict[str, Any]
        :raises ValueError: when this collection has an L3 pool and :meth:`columns_decided_by_store`
            names any column of the completed row
        """
        if self.l3_pool is None:
            return data
        completed = self.complete_written_row(data)
        decided = self.columns_decided_by_store(completed)
        if decided:
            raise ValueError(
                f"{type(self).__name__}: a write to {self.table_name!r} reaches L1 and L2 before L3, so "
                f"its row must be the row L3 will hold, but the database decides {list(decided)!r}. "
                f"name every one of them in the row, with the value it should store"
            )
        return completed

    async def _stored_row(self, entity_id: Any, data: dict[str, Any]) -> dict[str, Any] | None:
        """the whole row L3 holds after a committed write of ``data``: ``data`` itself, or a read of it.

        The row is read from L3 only when :meth:`columns_decided_by_store` names a column of it;
        never on a collection with no L3 pool. The read runs after the commit, so it sees this write or a later one; either is what
        L3 holds, and the caller's fences decide whether it is cached.

        A read that fails answers ``None``, which caches nothing: the write has committed, so the
        save still succeeds, and the next read of the key goes to L3. A read that finds no row
        (deleted since the commit) answers ``None`` too. A cancelled read drops the key from this
        process's L1, which may hold the row as sent, and propagates.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param data: the row as written, stamped
        :ptype data: dict[str, Any]
        :return: the row L3 holds, or ``None`` when it could not be read
        :rtype: dict[str, Any] | None
        """
        # never completed (complete_written_row): the write sent ``data`` as given, and an update
        # keeps the stored value of a column it leaves out, so only a read knows that value.
        decided = () if self.l3_pool is None else self.columns_decided_by_store(data)
        stored: dict[str, Any] | None = data
        if decided:
            stored = None
            try:
                stored = await self.fetch_from_store(entity_id)
            except Exception as exc:
                contain(
                    exc,
                    log=log,
                    what="reading back a row the database completed failed; nothing caches it and the next read goes to L3",
                    extra={
                        "entity_id": str(entity_id),  # convert at border: log extra_data field
                        "table": self.table_name,
                        "decided_by_store": list(decided),
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
            # BaseException after Exception: a cancellation is not an Exception, and leaves L1
            # holding the row as sent unless it is dropped here.
            except BaseException:
                self._evict_l1(entity_id)
                raise
            else:
                if stored is None:
                    log.info(
                        "a row the database completed was deleted before it was read back; it is cached nowhere",
                        extra={"extra_data": {"entity_id": str(entity_id), "table": self.table_name}},
                    )
        return stored

    async def _drop_unread_row(self, entity_id: Any) -> None:
        """drop a committed row that could not be read back from this replica's L1 and from L2.

        L2 may hold the row this write replaced, so its key is deleted, which is always correct:
        the next read seeds it from L3. Peers are told by the write's own broadcast.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        """
        self._clear_l1_marker(entity_id)
        self._evict_l1(entity_id)
        await self._delete_from_l2(entity_id)

    @property
    def persists_l2_order(self) -> bool:
        """whether this collection's L3 stores the order a compare-and-swap won, and fences on it.

        ``False`` by default. :meth:`l2_cas_mutate` on a collection with an L3 pool requires
        ``True``: its winners persist independently, and only a write conditional on the stored
        order stops an earlier winner that lands last from overwriting a later one (see
        :mod:`threetears.core.collections.l2_order`). A collection answering ``True`` declares
        the ``l2_epoch`` / ``l2_revision`` columns and implements :meth:`save_ordered_to_store`;
        :class:`~threetears.core.collections.schema_backed.SchemaBackedCollection` does both from
        its declared schema.

        :return: whether :meth:`save_ordered_to_store` is implemented and the order columns exist
        :rtype: bool
        """
        return False

    async def save_ordered_to_store(self, data: dict[str, Any], *, conn: Any = None) -> int:
        """persist a compare-and-swap row to L3 only over a row whose stored order is older.

        ``data`` carries the order its swap won in ``l2_epoch`` / ``l2_revision``. The write lands
        when no row exists, or when the stored row's order is strictly older -- ``NULL`` being
        older than every order -- and otherwise leaves the stored row alone and reports 0 rows.
        That 0 is not a failure: the stored row came from a later swap, which built on this one.

        Public extension point, like :meth:`save_to_store`; only reached when
        :attr:`persists_l2_order` is ``True``.

        :param data: row payload, order columns included
        :ptype data: dict[str, Any]
        :param conn: optional backend-specific transaction handle the write joins
        :ptype conn: Any
        :return: rows affected: 1 when written, 0 when the stored order is newer or equal
        :rtype: int
        :raises NotImplementedError: on a collection that does not persist the order
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not persist the L2 order (persists_l2_order is False), so it "
            f"cannot write a compare-and-swap row fenced on it"
        )

    @abstractmethod
    async def delete_from_store(self, entity_id: Any) -> None:
        """delete one entity's row from the L3 durable tier, keyed by pk.

        public extension point — the L3 backend is **pluggable** (storage-
        agnostic): the SQL backend issues a DELETE, a git backend removes the
        entity's file, an in-memory backend drops the dict entry. invoked from
        :meth:`delete`.

        :param entity_id: pk value (single-pk) or tuple of pk values
            (composite-pk)
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        """
        ...

    @abstractmethod
    def serialize(self, data: dict[str, Any]) -> bytes:
        """encode row dict to bytes for the L2 (NATS KV) tier.

        public extension point. subclasses override to apply their
        JSON codec (typically :func:`threetears.core.serialization.serialize_to_json`)
        plus any domain-specific pre-encoding.

        :param data: row dict keyed by column name
        :ptype data: dict[str, Any]
        :return: serialized bytes ready for L2 write
        :rtype: bytes
        """
        ...

    @abstractmethod
    def deserialize(self, data: bytes) -> dict[str, Any]:
        """decode bytes from the L2 tier back to a row dict.

        public extension point. subclasses override to reverse
        :meth:`serialize`, rehydrating typed fields (UUID, Decimal,
        datetime) from their JSON representations.

        :param data: serialized bytes previously produced by
            :meth:`serialize`
        :ptype data: bytes
        :return: row dict keyed by column name
        :rtype: dict[str, Any]
        """
        ...

    # --- timestamp discipline across the L2 boundary ---
    #
    # One rule, enforced at both ends: every datetime in this system is timezone-aware UTC.
    # Write-side normalisation is the half that matters, because it is the only one that
    # PREVENTS anything. Read-side coercion is a legacy tail: it repairs values written before
    # the rule existed, says so in the log, and can be deleted once those age out.
    #
    # Coercing a naive value to UTC on read, alone, is the mistake rather than the fix. If the
    # value was local time, coercion shifts it silently by hours and stamps the result
    # authoritative -- worse than leaving a string, because it now looks correct. Normalising on
    # write means the guess has a shrinking, observable lifetime instead of a permanent one.

    def _normalise_datetimes_for_write(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return *data* with every :attr:`datetime_columns` value aware-UTC.

        A naive value is assumed UTC and stamped, because by the time a row reaches here the
        information needed to interpret it any other way is gone. That assumption is recorded
        at WARNING: it is a guess, and a caller producing naive timestamps has a bug upstream
        that will keep producing them until somebody sees this line.

        Copies rather than mutating: the caller's dict is often an entity's live row, and a
        serialization step that edits its input is a surprise nobody reads the code to find.
        """
        if not self.datetime_columns:
            return data
        out = dict(data)
        for column in self.datetime_columns:
            value = out.get(column)
            if isinstance(value, datetime) and value.tzinfo is None:
                log.warning(
                    "naive datetime normalised to UTC on write; the value's real offset is "
                    "unknowable here, so this is an assumption and the producer should be fixed",
                    extra={"extra_data": {"table": self.table_name, "column": column}},
                )
                out[column] = value.replace(tzinfo=UTC)
        return out

    def decode_row(self, data: bytes) -> dict[str, Any]:
        """decode one stored row of this collection: :meth:`deserialize`, then its declared instants.

        The one decode for text this collection's rows were stored as -- an L2 value, or a row the
        write buffer kept in L1 across a flush or a restart. :meth:`deserialize` is the subclass's
        codec; every :attr:`datetime_columns` value it leaves as text, or as a naive datetime, then
        comes back aware UTC, so a collection whose codec knows nothing of types (a durable-store
        one, a hand-written one) still hands its instants on typed.

        :param data: the stored bytes
        :ptype data: bytes
        :return: the row, its declared instants aware
        :rtype: dict[str, Any]
        :raises CorruptCacheEntry: when a declared instant will not parse
        """
        return self._rehydrate_datetimes(self.deserialize(data))

    def _rehydrate_datetimes(self, row: dict[str, Any]) -> dict[str, Any]:
        """Restore :attr:`datetime_columns` from the ISO strings the L2 codec produced.

        A codec that already parsed the column (a dynamic collection's) may hand back a naive
        datetime for a value stored before write-side normalisation; it is read as UTC exactly as
        the same value left as text is.

        :raises CorruptCacheEntry: when a value will not parse. The caller treats that as a
            cache miss and falls through to L3 rather than failing the read -- see the
            exception's own docstring for why that beats propagating or papering over it.
        """
        if not self.datetime_columns:
            return row
        for column in self.datetime_columns:
            value = row.get(column)
            if isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value)
                except ValueError as exc:
                    raise CorruptCacheEntry(self.table_name, column, value) from exc
            elif isinstance(value, datetime):
                parsed = value
            else:
                continue
            if parsed.tzinfo is None:
                log.warning(
                    "naive datetime read from L2 and assumed UTC; written before write-side "
                    "normalisation, or by something that bypasses it",
                    extra={"extra_data": {"table": self.table_name, "column": column}},
                )
                parsed = parsed.replace(tzinfo=UTC)
            row[column] = parsed
        return row

    # --- L1 cache (sync, for BaseEntity) ---
    #
    # these five methods are the synchronous cache-access API shared
    # with BaseEntity (and, transitively, the subclasses' __getitem__
    # and __setitem__ paths). they are public because BaseEntity and
    # some subclass-level collections (agent-tools ContextItems,
    # agent-memory MemoriesCollection) call them across the class
    # boundary -- the contract is "if you hold a collection reference
    # you may read/write its L1 through these five methods". mutations
    # always return a bool so the entity can fall back to in-memory
    # ``_changes`` when L1 is absent.

    def get_field_sync(self, entity_id: Any, field: str) -> Any:
        """read one column synchronously from the L1 cache.

        :param entity_id: primary-key value identifying the row
        :ptype entity_id: Any
        :param field: column name to read
        :ptype field: str
        :return: column value, or ``MISSING`` sentinel when L1 is
            absent, the row is not cached, or the column is absent
            from the cached row
        :rtype: Any
        """
        if self._l1 is None:
            return MISSING
        row = self._select_from_l1(entity_id)
        if row is None:
            return MISSING
        return row.get(field, MISSING)

    def set_field_sync(self, entity_id: Any, field: str, value: Any) -> bool:
        """write one column synchronously into the L1 cache.

        :param entity_id: primary-key value identifying the row
        :ptype entity_id: Any
        :param field: column name to write
        :ptype field: str
        :param value: new value for the column
        :ptype value: Any
        :return: true on successful write, false when L1 is absent or
            the row is not yet cached (caller must fall back to the
            in-memory change buffer)
        :rtype: bool
        """
        if self._l1 is None:
            return False
        row = self._select_from_l1(entity_id)
        if row is None:
            return False
        row[field] = value
        self._l1_upsert(row, self.primary_key_columns)
        return True

    def get_row_sync(self, entity_id: Any) -> dict[str, Any] | None:
        """read the full cached row for an entity, synchronously.

        :param entity_id: primary-key value identifying the row
        :ptype entity_id: Any
        :return: row dict, or ``None`` when L1 is absent or the row
            is not cached
        :rtype: dict[str, Any] | None
        """
        return self._select_from_l1(entity_id)

    def _select_from_l1(self, entity_id: Any, *, expiring: bool = False) -> dict[str, Any] | None:
        """The one L1 read, applying a row's declared expiry only where a miss is repairable.

        Every reader **in this class** routes through here. Nothing cached in L1
        ages; the one expiry is the row's own (:attr:`expires_at_column`), data the
        row carries. Callers that repair a miss by pulling through (:meth:`ensure`,
        :meth:`_resolve_row`) pass ``expiring=True``; a
        reporting caller (:meth:`get_row_sync` and the like) does not, since hiding
        a row there turns updating an entity past its expiry into a crash.

        :param entity_id: primary-key value identifying the row
        :ptype entity_id: Any
        :param expiring: whether to apply the row's declared expiry
        :ptype expiring: bool
        :return: row dict, or ``None`` when L1 is absent, the row is not
            cached, or (when ``expiring``) the row has expired
        :rtype: dict[str, Any] | None
        """
        l1 = self._l1_holding_table()
        if l1 is None or self._l1_drops_running:
            # a table drop announced and still deleting: no row of the table is served (drop_cached_table)
            return None
        row: dict[str, Any] | None = l1.select_by_id(
            self.table_name,
            self.normalize_pk(entity_id),
            self.primary_key_columns,
        )
        if expiring and row is not None and self._row_is_expired(row):
            self._evict_l1(entity_id)
            row = None
        return row

    def _row_is_expired(self, row: dict[str, Any]) -> bool:
        """whether ``row``'s declared expiry time has passed.

        :param row: a row from any tier
        :ptype row: dict[str, Any]
        :return: ``True`` when the collection declares :attr:`expires_at_column` and the row's
            value there is at or before now; ``False`` otherwise, including for a ``None`` value
        :rtype: bool
        :raises TypeError: when the expiry column holds something that is not a time
        """
        column = self.expires_at_column
        if column is None:
            return False
        value = row.get(column)
        if value is None:
            return False
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise TypeError(f"{self.table_name}.{column} must hold a datetime, got {type(value).__name__}")
        if value.tzinfo is None:
            # the platform writes aware UTC; a naive value here is an L1 SQLite read, which drops
            # the zone on the way back out, not a local time.
            value = value.replace(tzinfo=UTC)
        return value <= datetime.now(UTC)

    @property
    def _declares_deferred_l3_writes(self) -> bool:
        """whether this collection's L3 writes are MEANT to wait, whatever it was wired with.

        :return: ``True`` for ``l3_write_policy="write_behind"``, or for no declared policy when
            the process-wide strategy defers this table
        :rtype: bool
        """
        if self.l3_write_policy is not None:
            return self.l3_write_policy == "write_behind"
        return self._flush_strategy != FlushStrategy.ALWAYS and self.table_name in self._flush_tables

    @property
    def _defers_l3_writes(self) -> bool:
        """whether this collection's L3 writes actually go through its write buffer.

        :return: ``True`` when writes are meant to wait and a write buffer exists
        :rtype: bool
        """
        return self._declares_deferred_l3_writes and self._write_buffer is not None

    @property
    def _negative_cache_writes_advance(self) -> bool:
        """whether this collection's committed writes must advance the table's write generation.

        Deliberately independent of L2. Absences are recorded by READERS, which may be other pods
        with L2 while this one has none; a writer that skipped the advance because it has no L2
        client of its own would leave their absences answering over its commit.

        :return: ``True`` when :attr:`negative_cache_max_age` is set and an L3 pool exists
        :rtype: bool
        """
        return self.negative_cache_max_age is not None and self.l3_pool is not None

    @property
    def _negative_cache_active(self) -> bool:
        """whether this collection records and trusts absences, which also makes L2 writes strict.

        :return: ``True`` when writes advance the generation and L2 and a generation source exist
        :rtype: bool
        """
        return (
            self._negative_cache_writes_advance
            and self._nats_client is not None
            and self._registry.readable_generation_source is not None
        )

    async def _current_generation(self) -> tuple[str | None, str | None]:
        """this table's write generation, or ``None`` when it cannot be read, with why it could not.

        ``None`` means no absence may be trusted or recorded this time; the caller asks L3. Why is ``None``
        when there is no source to read (absence caching off), and said when a source could not answer: a
        miss the caller then reads from L3 is a slow path (:data:`SLOW_NO_GENERATION_L3_READ`).

        :return: the generation token or ``None``, and why it could not be read or ``None``
        :rtype: tuple[str | None, str | None]
        """
        source = self._registry.readable_generation_source
        if source is None:
            return None, None
        try:
            return await source.current(self.table_name), None
        except ChangeLogKeyRefusedError as exc:
            # a wiring error, not an outage: said at ERROR once, and the reader answers every later read at once
            _note_refused_change_log(exc)
            return None, "the pod may not read the table's change log"
        except GenerationUnavailableError as exc:
            # every lookup lands here while the source is down; one warning per interval says so.
            # absence of a previous warning means never warned, not a warning at time zero.
            now = time.monotonic()
            last = self._last_generation_warning
            if last is None or now - last >= _GENERATION_WARNING_INTERVAL_SECONDS:
                self._last_generation_warning = now
                log.warning(
                    "write generation unavailable; asking L3 rather than trusting a recorded absence",
                    extra={"extra_data": {"table": self.table_name, "error": str(exc)}},
                )
            return None, "the write generation is unavailable (L2 down)"

    async def _advance_generation(
        self, changed: Sequence[ChangedRow] | None, *, reach: WholeReach | None = None
    ) -> GenerationUnavailableError | None:
        """advance this table's write generation after a committed write, when negative caching is on.

        :param changed: the rows the write changed, stored as the epoch's change; ``None`` for the whole table
        :ptype changed: Sequence[ChangedRow] | None
        :param reach: a whole-table change's key prefixes or reason, which its record names
        :ptype reach: WholeReach | None
        :return: the failure, for the caller to raise once the rest of the write path has run, or
            ``None`` when the generation advanced or nothing needed advancing
        :rtype: GenerationUnavailableError | None
        """
        # the opt-in is checked before anything else is touched, so a collection that never opted
        # in runs none of this path however it was assembled. L2 is deliberately not part of it.
        if not self._negative_cache_writes_advance:
            return None
        # a source that cannot read leaves absence caching off, so there is no absence to invalidate
        source = self._registry.readable_generation_source
        if source is None:
            return None
        try:
            token = await advance_for_write(
                source,
                self.table_name,
                self._with_tenants(changed),
                schema=self._l3_schema_named(),
                tenancy=self._own_tenancy(),
                **_reach_kw(reach),
            )
            if token is None:
                # a source that advanced nothing (a pod whose broker names no generation for the
                # table). A switched-on table may write on regardless; an absence cache may not,
                # because every absence recorded under the unmoved generation stays trusted.
                raise _unadvanced_absence_error(self.table_name)
        except GenerationUnavailableError as exc:
            log.error(
                "write generation could not be advanced after a committed write; absences recorded "
                "before it stay trusted until they expire",
                extra={"extra_data": {"table": self.table_name, "error": str(exc)}},
            )
            return exc
        return None

    @property
    def writes_delta_files(self) -> bool:
        """whether every commit of this collection's rows saves a delta file before it commits
        (:mod:`~threetears.core.collections.delta_files`); only a table declared so opts in
        (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`).

        :return: ``False`` here: a collection with no table schema has no columns to type a file by
        :rtype: bool
        """
        return False

    def table_delta(self) -> TableDelta:
        """an empty delta of this collection's table, for a transaction to record its writes in.

        :return: never: see :attr:`writes_delta_files`
        :rtype: TableDelta
        :raises TypeError: always, here
        """
        raise TypeError(f"{type(self).__name__}: a collection with no table schema keeps no delta files")

    @property
    def advances_write_generation(self) -> bool:
        """whether a commit of this collection's rows advances its table's write generation, by a generation source
        or in L2; only such a commit uses a change record a row (:meth:`changed_row`).

        :return: ``True`` when the collection is switched on (:attr:`write_generation`) or keeps its table's
            generation in L2 (:attr:`keeps_write_generation_in_l2`)
        :rtype: bool
        """
        return self._write_generation_on or self.keeps_write_generation_in_l2

    @property
    def _write_generation_on(self) -> bool:
        """whether this collection is switched on: every write path advances the table's generation.

        :return: ``True`` when the class declares ``WRITE_GENERATION``, the collection was not
            built with ``NO_L2``, and its registry carries a generation source
        :rtype: bool
        """
        registry = self.registry
        return (
            isinstance(self.write_generation, WriteGeneration)
            and not getattr(self, "_no_l2_by_design", False)
            and registry is not None
            and registry.generation_source is not None
        )

    def _with_tenants(self, changed: Sequence[ChangedRow] | None) -> Sequence[ChangedRow] | None:
        """``changed`` with each row's tenant named from this table's declared tenancy (:func:`rows_with_tenants`).

        :param changed: the rows, or ``None`` for the whole table
        :ptype changed: Sequence[ChangedRow] | None
        :return: the rows, each with its tenant
        :rtype: Sequence[ChangedRow] | None
        """
        if self.tenancy.kind == "undeclared":
            _note_undeclared_tenancy(self.table_name)
        return rows_with_tenants(self.tenancy, changed)

    def _own_tenancy(self) -> Tenancy | None:
        """the tenancy this collection's own advance keys its records by: its class's declaration, never a lookup.

        WHY: the registry lookup (:func:`~threetears.core.collections.generation.tenancy_of_table`) finds a
        declaration by the name a class gives its table, and an instance may be bound to another: the hub's audit
        collection declares ``platform_audit.audit_events`` and each instance writes ``<schema>_audit.audit_events``,
        answering ``audit_events``. Asked by the bound name, the lookup found no class, took its undeclared fallback
        and reported the table undeclared (once a process on the hub, 2026-12-09), a fallback that becomes a refusal.
        The collection holds its own declaration; the lookup is only for a writer that holds none.

        :return: the class's tenancy; ``None`` when it declares none, for the lookup (and its report) as before
        :rtype: Tenancy | None
        """
        return None if self.tenancy.kind == "undeclared" else self.tenancy

    def _l3_schema_named(self) -> str | None:
        """the schema this collection's L3 writes land in, as its registry names it (``set_l3_schema``).

        :return: the schema, or ``None`` when the registry names none
        :rtype: str | None
        """
        registry = self.registry
        return None if registry is None else registry.l3_schema

    def _record_rows(self, changed: Sequence[ChangedRow]) -> list[ChangedRow]:
        """``changed`` as this process records them itself (an L2-first commit): each row under its tenant.

        The declared tenancy names every row's tenant: a tenant column's value, or, for a ``TENANT_BY_SCHEMA``
        table, the schema this collection's L3 writes land in. A schema table whose registry names no schema is
        refused, never put on ``_all``, where none of its pods read it.

        :param changed: the rows
        :ptype changed: Sequence[ChangedRow]
        :return: the rows, each with its tenant
        :rtype: list[ChangedRow]
        :raises SchemaTenantUnknownError: when the table is declared per schema and the registry names no schema
        """
        rows = list(self._with_tenants(changed) or ())
        if self.tenancy.kind != "schema":
            return rows
        schema = self._l3_schema_named()
        if schema is None:
            raise SchemaTenantUnknownError(_unnamed_schema_message(self.table_name))
        return [
            row if row.tenant is not None else row.model_copy(update={"tenant": record_tenant(schema, self.tenancy)})
            for row in rows
        ]

    def _refuse_an_unnamed_schema(self) -> None:
        """refuse, at construction, an agent-schema collection whose own writes would be recorded with no schema.

        :return: nothing
        :rtype: None
        :raises ValueError: when the table is declared per schema, records its changes (switched on, caching
            absences, or committing L2-first), its registry's source keeps the change log itself, and the
            registry names no schema
        """
        registry = self.registry
        if self.tenancy.kind != "schema" or registry is None or registry.l3_schema is not None:
            return
        recorded = (
            isinstance(self.write_generation, WriteGeneration | L2WriteGeneration)
            or self.negative_cache_max_age is not None
            or self.l2_first is not None
        )
        if recorded and records_changes(registry.generation_source):
            raise ValueError(_unnamed_schema_message(self.table_name))

    async def _bump_generation(self, changed: Sequence[ChangedRow] | None, *, reach: WholeReach | None = None) -> _Bump:
        """advance this table's write generation once, for one commit that changed ``changed``.

        Only a switched-on collection advances here (:attr:`_write_generation_on`). The advance is
        this registry's own, so its mark for the table accounts for it without a broadcast. The
        rows are the epoch's change: a source that keeps the epoch change log stores them with the
        advance (:func:`~threetears.core.collections.epoch_change.advance_recording`), so a pod that
        misses a broadcast applies exactly them.

        :param changed: the rows the commit publishes a message for, one each; ``None`` when it
            changed the whole table and publishes none. Inside a settling transaction that more than
            one instance of the table wrote, the shared advance covers every instance's rows
        :ptype changed: Sequence[ChangedRow] | None
        :return: the generation written and the row count to stamp on those messages; a failure for
            the caller to raise once its write path has run; or nothing, when nothing was advanced
        :rtype: _Bump
        """
        registry = self.registry
        rows = 1 if changed is None else len(changed)
        if self.keeps_write_generation_in_l2 and registry is not None and rows >= 1:
            return await self._advance_l2_generation(registry, changed, reach=reach)
        if not self._write_generation_on or registry is None or rows < 1:
            return _NO_BUMP
        shared = shared_advance_for(self.table_name)
        if shared is None:
            return await self._advance_for_commit(registry, changed, reach=reach)
        if not isinstance(shared.bump, _Bump):
            # the first instance of the table to settle advances it for every instance's rows
            shared.bump = await self._advance_for_commit(registry, shared.changed)
        elif shared.bump.token is not None:
            registry.account_generation(self.table_name, shared.bump.token)
        return shared.bump

    async def _advance_for_commit(
        self, registry: CollectionRegistry, changed: Sequence[ChangedRow] | None, *, reach: WholeReach | None = None
    ) -> _Bump:
        """advance this table's write generation once, for a commit that changed ``changed``.

        :param registry: this collection's registry, which carries a generation source
        :ptype registry: CollectionRegistry
        :param changed: the rows the commit publishes a message for, across every instance of the
            table; ``None`` when it changed the whole table
        :ptype changed: Sequence[ChangedRow] | None
        :return: what the advance came to
        :rtype: _Bump
        """
        source = registry.generation_source
        assert source is not None  # narrow: _write_generation_on
        rows = 1 if changed is None else len(changed)
        try:
            token = await advance_for_write(
                source,
                self.table_name,
                self._with_tenants(changed),
                schema=self._l3_schema_named(),
                tenancy=self._own_tenancy(),
                **_reach_kw(reach),
            )
        except GenerationNotCommittedError as exc:
            # the commit did not land (a rolled-back transaction settling): nothing to advance
            log.info(
                "no write generation to advance: the commit these rows were written in did not land",
                extra={"extra_data": {"table": self.table_name, "rows": rows, "error": str(exc)}},
            )
            return _Bump(failure=exc)
        except GenerationUnavailableError as exc:
            log.error(
                "write generation could not be advanced after a committed write; a pod following "
                "the table cannot tell from it that this write happened",
                extra={"extra_data": {"table": self.table_name, "rows": rows, "error": str(exc)}},
            )
            return _Bump(failure=exc)
        if not isinstance(token, str) or not token:
            if self._negative_cache_writes_advance and source_reads(source):
                # this table also caches absences, and those trust an unmoved generation: an
                # advance that moved nothing is a failed one for them
                unadvanced = _unadvanced_absence_error(self.table_name)
                log.error(
                    "write generation was not advanced after a committed write; absences recorded "
                    "before it stay trusted until they expire",
                    extra={"extra_data": {"table": self.table_name, "rows": rows, "error": str(unadvanced)}},
                )
                return _Bump(failure=unadvanced)
            # a source that does not say what it wrote: advanced, but nothing to stamp or count.
            return _NO_BUMP
        registry.account_generation(self.table_name, token)
        return _Bump(token=token, rows=rows)

    @property
    def keeps_write_generation_in_l2(self) -> bool:
        """whether this collection keeps its table's write generation in L2, beside its rows.

        :return: ``True`` when the class declares ``L2_WRITE_GENERATION`` and the collection has an
            L2 client; such a table is followed by its registry
            (:meth:`CollectionRegistry.catch_up_l2_generations`)
        :rtype: bool
        """
        return isinstance(self.write_generation, L2WriteGeneration) and self._nats_client is not None

    def _l2_generation_key(self) -> str:
        """the L2 key this table's write generation is kept under, beside its rows in the owner's scope.

        A table name is ``[a-z_]``, so ``{table}-generation`` names no table and the key can be no row's.

        :return: ``{scope}.{table}-generation``
        :rtype: str
        :raises L2ScopeNotConfiguredError: when the registry carries no key scope
        """
        scope = self._registry.kv_key_scope
        if scope is None:
            raise L2ScopeNotConfiguredError(
                f"{self.table_name}: no kv_key_scope on this collection's registry, so its write generation "
                f"would carry no principal segment"
            )
        return f"{scope}.{self.table_name}-generation"

    def _l2_epoch_key(self, token: str) -> str:
        """the L2 key the change record of the advance that wrote ``token`` is kept under.

        :param token: the generation that advance wrote, ``{incarnation}:{count}``
        :ptype token: str
        :return: ``{scope}.{table}-epoch.{incarnation}.{count}``
        :rtype: str
        :raises GenerationUnavailableError: when ``token`` is not followable
        """
        parts = split_generation_token(token)
        if parts is None:
            raise GenerationUnavailableError(f"generation {token!r} of {self.table_name!r} names no epoch change")
        generation_key = self._l2_generation_key()
        return f"{generation_key.removesuffix('-generation')}-epoch.{parts[0]}.{parts[1]}"

    async def l2_epoch_change(self, table_name: str, token: str) -> EpochChange | None:
        """the change record of this L2-kept table's advance that wrote ``token``, as L2 holds it.

        The reader a registry catches an L2-kept table up through
        (:meth:`CollectionRegistry.catch_up_l2_generations`); it has the shape of
        :meth:`~threetears.core.collections.epoch_change.EpochChangeReader.change`.

        :param table_name: the table; this collection's
        :ptype table_name: str
        :param token: the generation that advance wrote
        :ptype token: str
        :return: the record, or ``None`` when L2 does not hold it
        :rtype: EpochChange | None
        :raises GenerationUnavailableError: when L2 cannot be read, or holds no record of this epoch there
        """
        try:
            kv = await self._ensure_kv()
            raw = None if kv is None else await kv.get(key=self._l2_epoch_key(token))
        except KvError as exc:
            raise GenerationUnavailableError(
                f"the change of {table_name!r} at {token!r} could not be read from L2: {exc}"
            ) from exc
        if raw is None:
            return None
        return read_epoch_change(raw, table_name, token)

    async def watch_l2_write_generation(self) -> AsyncIterator[str | None]:
        """this L2-kept table's write generation as it stands, then each value it takes, until the caller stops.

        Pushed through the bucket's key watch on the generation key, so a replica follows the table by
        each advance rather than by a timed pass (``threetears.epoch.follow_l2_kept_tables``).

        :return: the generation tokens, in order; ``None`` when the key was deleted
        :rtype: AsyncIterator[str | None]
        :raises GenerationUnavailableError: when the bucket cannot be opened or cannot watch the key
        """
        try:
            kv = await self._ensure_kv()
        except KvError as exc:
            raise GenerationUnavailableError(
                f"write generation for {self.table_name!r} could not be watched: {exc}"
            ) from exc
        watch_key = getattr(kv, "watch_key", None)
        if kv is None or watch_key is None:
            raise GenerationUnavailableError(f"write generation for {self.table_name!r} has no key to watch")
        # sender-posture: own-consumer -- a generation counts only through the KV key watch, which takes an update only with its own consumer's ack reply
        async with aclosing(watch_key(key=self._l2_generation_key())) as updates:
            async for update in updates:
                value = update.value
                yield None if value is None else value.decode("utf-8", errors="replace")

    async def l2_write_generation(self) -> str | None:
        """this table's write generation as L2 holds it, for the pass that judges a follower's mark.

        A table with none yet is given one, its first incarnation at count zero, as the epoch bucket
        mints one on a first read: a follower's mark then has an incarnation for the first write's
        advance to follow, rather than reading that write as a replaced store.

        :return: the token, ``{incarnation}:{count}``; ``None`` only without an L2 client
        :rtype: str | None
        :raises GenerationUnavailableError: when L2 cannot be read, or holds a value that is no token
        """
        try:
            kv = await self._ensure_kv()
            if kv is None:
                return None
            key = self._l2_generation_key()
            raw = await kv.get(key=key)
            if raw is None:
                minted = f"{uuid7()}:0".encode()
                raw = minted if await kv.create(key=key, value=minted) is not None else await kv.get(key=key)
        except KvError as exc:
            raise GenerationUnavailableError(
                f"write generation for {self.table_name!r} could not be read from L2: {exc}"
            ) from exc
        if raw is None:
            raise GenerationUnavailableError(f"write generation for {self.table_name!r} vanished while being minted")
        token = raw.decode("utf-8", errors="replace")
        if split_generation_token(token) is None:
            raise GenerationUnavailableError(f"write generation for {self.table_name!r} is malformed: {raw!r}")
        return token

    async def _advance_l2_generation(
        self, registry: CollectionRegistry, changed: Sequence[ChangedRow] | None, *, reach: WholeReach | None = None
    ) -> _Bump:
        """advance this table's write generation in L2 by compare-and-swap, and store the epoch's change beside it.

        This process's advances of the table take turns, so its own writes never contend for the key; a
        peer's do, and lose a round to it at most. The change record goes under
        :meth:`_l2_epoch_key`, so a replica that misses the write's broadcast applies exactly its rows.
        Rows too many for one record advance once per run
        (:func:`~threetears.core.collections.epoch_change.changed_row_runs`), each run its own record; the
        write's generation is the last.

        :param registry: this collection's registry, which accounts for the advance
        :ptype registry: CollectionRegistry
        :param changed: the rows the write publishes a message for; ``None`` for the whole table
        :ptype changed: Sequence[ChangedRow] | None
        :return: the generation written and the row count to stamp; a failure for the caller to raise
            once its write path has run, when the key could not be advanced or its change not stored
        :rtype: _Bump
        """
        rows = 1 if changed is None else len(changed)
        token = ""
        try:
            runs: list[list[ChangedRow] | None] = (
                [None] if changed is None else list(changed_row_runs(self.table_name, changed))
            )
            kv = await self._ensure_kv()
            if kv is None:
                raise KvError(f"{self.table_name}: no L2 client to keep the epoch's change in")
            for run in runs:
                async with self._l2_generation_lock:
                    token = await self._advance_l2_generation_key()
                await kv.put(
                    key=self._l2_epoch_key(token),
                    value=epoch_change_record(self.table_name, token, run, reach=reach if run is None else None),
                    ttl=EPOCH_CHANGE_MAX_AGE,
                )
                # each run's advance is this registry's own: it needs no broadcast to be counted
                registry.account_generation(self.table_name, token)
        except (KvError, ConcurrentModificationError, GenerationUnavailableError) as exc:
            failure = GenerationUnavailableError(
                f"write generation for {self.table_name!r} could not be advanced in L2: {exc}"
            )
            log.error(
                "write generation could not be advanced in L2 after a write; a replica that misses this "
                "write's broadcast cannot tell from it",
                extra={"extra_data": {"table": self.table_name, "rows": rows, "error": str(exc)}},
            )
            return _Bump(failure=failure)
        return _Bump(token=token, rows=rows)

    async def _advance_l2_generation_key(self) -> str:
        """move the generation key on by one, minting a new incarnation when it holds none.

        :return: the token this advance wrote
        :rtype: str
        :raises KvError: when L2 cannot be reached
        :raises ConcurrentModificationError: when peers kept winning past the retry budget
        """
        kv = await self._ensure_kv()
        if kv is None:
            raise KvError(f"{self.table_name}: no L2 client to keep the write generation in")
        key = self._l2_generation_key()
        for _ in range(_L2_GENERATION_CAS_ATTEMPTS):
            entry = await kv.get_entry(key=key)
            parts = None if entry is None else split_generation_token(entry[0].decode("utf-8", errors="replace"))
            if parts is None:
                # none yet, or a value no follower can count: a new incarnation, which every follower
                # past its first sight judges REPLACED and is behind on
                written = f"{uuid7()}:1"
            else:
                written = f"{parts[0]}:{parts[1] + 1}"
            if entry is None:
                won = await kv.create(key=key, value=written.encode())
            else:
                won = await kv.update(key=key, value=written.encode(), revision=entry[1])
            if won is not None:
                return written
            await asyncio.sleep(random.uniform(0, _CAS_RETRY_BACKOFF_SECONDS))  # noqa: S311 - jitter, not security
        raise ConcurrentModificationError(self.table_name, key, datetime.min)

    async def _bump_after_commit(
        self, changed: Sequence[ChangedRow] | None, *, reach: WholeReach | None = None
    ) -> _Bump:
        """advance the generation after one commit to L3, on the paths that always have.

        :meth:`save_entity` and :meth:`l2_cas_mutate` advanced the generation for a collection
        that caches absences before any table could be switched on, and still do, exactly as
        before, when the collection is not.

        :param changed: the rows the commit changed; ``None`` when it changed the whole table
        :ptype changed: Sequence[ChangedRow] | None
        :param reach: for a whole-table change, the key prefixes it reached or its reason (an operator's reset): its
            epoch record names them, so a follower reads only those prefixes, or the table as on a first start
        :ptype reach: WholeReach | None
        :return: what the advance came to; for a collection not switched on, at most a failure
        :rtype: _Bump
        """
        if self.advances_write_generation:
            return await self._bump_generation(changed, reach=reach)
        failure = await self._advance_generation(changed, reach=reach)
        return _NO_BUMP if failure is None else _Bump(failure=failure)

    @asynccontextmanager
    async def _write_heard(
        self,
        entity_ids: Sequence[Any],
        rows: Sequence[dict[str, Any] | None],
        *,
        cascaded: Sequence[CascadedRows] = (),
    ) -> AsyncIterator[None]:
        """send a write naming its rows (:meth:`_naming_changed`), and when it raises with its outcome unknown, announce
        every row it may have written before the error goes on.

        The one place a write on the collection's own pool (one statement, or a transaction of its own) is heard
        however it ended: a statement or ``COMMIT`` whose reply never came (a dropped connection, a timeout, a
        cancellation) may have landed, and the caller, raising, never reaches the announcement it makes after a write
        returns. So each row is evicted from L1 and L2 and announced in one advance of the table
        (:meth:`invalidate_cache_many`), and every row a delete's foreign-key actions reached through its own collection
        (``announce_delete_cascade``), shielded from a cancellation, and the write's own error raised after. A spurious
        announcement costs a reader one re-read; a missed one leaves every pod serving what L3 no longer holds (every
        epoch heard). A write the database refused with its own error
        (:func:`~threetears.core.collections.caller_transaction.outcome_known`) did not land and announces nothing. A failure to announce is logged and the write's error raised: it is the caller's.

        A write joined to a caller's transaction needs none of this: it is enrolled there before it is sent, and
        settled however the transaction ends (:class:`~threetears.core.collections.caller_transaction.CallerTransaction`).

        :param entity_ids: the keys the write may change, pk values or tuples in declared order
        :ptype entity_ids: Sequence[Any]
        :param rows: the row each key's write saw, for its invalidation columns (None where none was seen)
        :ptype rows: Sequence[dict[str, Any] | None]
        :param cascaded: the rows of other tables the write reaches (a stamped delete's foreign-key actions)
        :ptype cascaded: Sequence[CascadedRows]
        :return: the block's context
        :rtype: AsyncIterator[None]
        """
        with self._naming_changed([self.changed_row(key, row) for key, row in zip(entity_ids, rows, strict=True)]):
            try:
                yield
            # BaseException, not Exception: a cancelled write's outcome is as unknown as a dropped connection's
            except BaseException as error:  # prawduct:allow prawduct/broad-except -- announced, then re-raised
                if not outcome_known(error):
                    await asyncio.shield(self._announce_unknown_outcome(entity_ids, rows, cascaded, error))
                raise

    async def _announce_unknown_outcome(
        self,
        entity_ids: Sequence[Any],
        rows: Sequence[dict[str, Any] | None],
        cascaded: Sequence[CascadedRows],
        error: BaseException,
    ) -> None:
        """announce every row a write whose outcome is unknown may have written (:meth:`_write_heard`); a failure to is
        logged, never raised over the write's own error.

        :param entity_ids: the write's keys
        :ptype entity_ids: Sequence[Any]
        :param rows: the row each key's write saw
        :ptype rows: Sequence[dict[str, Any] | None]
        :param cascaded: the rows of other tables it reached
        :ptype cascaded: Sequence[CascadedRows]
        :param error: what the write raised
        :ptype error: BaseException
        :return: nothing
        :rtype: None
        """
        log.warning(
            "a write's outcome is unknown; every row it may have written is announced",
            extra={
                "extra_data": {"table": self.table_name, "rows": len(entity_ids), "error": f"{type(error).__name__}"}
            },
        )
        try:
            await self.invalidate_cache_many(list(entity_ids), rows=list(rows))
            if cascaded:
                await announce_delete_cascade(self, cascaded)
        except (
            Exception
        ) as failure:  # prawduct:allow prawduct/broad-except -- contained; the write's own error is raised
            contain(
                failure,
                log=log,
                what="a write whose outcome is unknown could not be announced in full; the write's own error is raised",
                extra={"table": self.table_name, "error": f"{type(error).__name__}"},
                level="error",
            )

    def _naming_changed(self, rows: Sequence[ChangedRow]) -> AbstractContextManager[None]:
        """name ``rows`` on every L3 write request made inside the block (``CHANGED_ROWS_FIELD``).

        A pod's broker advances the table's generation after it commits the write and stores the
        epoch's change record from these rows; a write that names none leaves the epoch's keys unknown.

        :param rows: the rows the write changes
        :ptype rows: Sequence[ChangedRow]
        :return: the naming context
        :rtype: AbstractContextManager[None]
        """
        return naming_changed_rows(self.table_name, [row.model_dump(exclude_none=True) for row in rows])

    def changed_row(
        self, entity_id: Any, row: dict[str, Any] | None = None, *, l2_key_current: bool = False
    ) -> ChangedRow:
        """one row a commit changed, as its epoch's change record names it and its row message would.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared column order
        :ptype entity_id: Any
        :param row: the row the write saw, for the declared invalidation columns; ``None`` when none
        :ptype row: dict[str, Any] | None
        :param l2_key_current: whether a revision-fenced write left this registry's scoped L2 key
            holding the newest value
        :ptype l2_key_current: bool
        :return: the changed row
        :rtype: ChangedRow
        """
        values = entity_id if isinstance(entity_id, tuple) else (entity_id,)
        registry = self.registry
        return ChangedRow(
            ids=[key_text(value) for value in values],  # convert at border: epoch change record pk values
            l2_current_scope=registry.kv_key_scope if l2_key_current and registry is not None else None,
            columns=self._invalidation_values(row),
        )

    def _invalidation_values(self, row: dict[str, Any] | None) -> dict[str, str | None] | None:
        """the declared :attr:`invalidation_columns`' values in ``row``, as a row message carries them.

        :param row: the row a write saw, or ``None`` when it saw none
        :ptype row: dict[str, Any] | None
        :return: column name to its value's string form (``None`` stays ``None``; a column the row
            does not carry is left out), or ``None`` when no column is declared or no row was seen
        :rtype: dict[str, str | None] | None
        """
        if not self.invalidation_columns or row is None:
            return None
        return {
            # convert at border: invalidation wire-envelope column values
            column: None if row[column] is None else key_text(row[column])
            for column in self.invalidation_columns
            if column in row
        }

    async def _row_before_delete(self, entity_id: Any) -> dict[str, Any] | None:
        """the row a delete is about to remove, when its message must carry columns of it.

        Read from the tier that holds the truth: L3 when there is one, otherwise this process's L1
        and then L2. Nothing is read for a collection that declares no
        :attr:`invalidation_columns`.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: the row, or ``None`` when no column is declared or no tier holds the row
        :rtype: dict[str, Any] | None
        """
        if not self.invalidation_columns:
            return None
        if self.l3_pool is not None:
            return await self.fetch_from_store(entity_id)
        row = self._select_from_l1(entity_id)
        return row if row is not None else await self._get_from_l2(entity_id)

    def _absent_marker_key(self, entity_id: Any) -> str:
        """the L1 marker key for one pk: table-qualified, digested so any pk shape fits.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: the key
        :rtype: str
        """
        body = "\x1f".join(key_text(v) for v in self.normalize_pk(entity_id))
        return f"{self.table_name}.{hashlib.sha256(body.encode('utf-8')).hexdigest()}"

    def _l1_marker_matches(self, entity_id: Any, generation: str) -> bool:
        """whether this pod's L1 holds a live absent-marker for ``entity_id`` under ``generation``.

        A marker under any other generation, or past its deadline (the cover for writers that
        predate the write marks), is removed.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param generation: the table's current write generation
        :ptype generation: str
        :return: ``True`` when the marker may answer
        :rtype: bool
        """
        if self._l1 is None:
            return False
        self._drop_markers_of_moved_generations(generation)
        key = (self.table_name, self._absent_marker_key(entity_id))
        row = self._l1.select_by_id(_ABSENT_MARKER_TABLE, key, _ABSENT_MARKER_PK)
        if row is None:
            return False
        if row["generation"] == generation and time.monotonic() < float(row["deadline"]):
            return True
        self._l1.delete_by_id(_ABSENT_MARKER_TABLE, key, _ABSENT_MARKER_PK)
        return False

    def _drop_markers_of_moved_generations(self, generation: str) -> None:
        """drop every marker of this table recorded under a generation other than ``generation``.

        Runs once per generation this pod sees its table at: a marker under a generation the
        table has moved past can never answer again, so it goes when the move is seen rather than
        when its own key is next read -- which, for a key looked up once, is never.

        :param generation: the table's current write generation
        :ptype generation: str
        :return: None
        :rtype: None
        """
        if self._l1 is None or generation == self._marker_generation:
            return
        # the table's markers by their key's prefix, a page a statement (``keyed.keyset_rows`` over the L1)
        dead = run_inline(
            keyed.keyset_rows(
                inline_l1(self._l1),
                _ABSENT_MARKER_TABLE,
                columns=["key"],
                by={"table_name": self.table_name},
                order=[Sort("key", cast=None)],
                where=[Fragment('t."generation" != $1', (generation,))],
                page=_ABSENT_MARKER_TRIM,
            )
        )
        self._l1.delete_many_by_id(
            _ABSENT_MARKER_TABLE, [(self.table_name, row["key"]) for row in dead], _ABSENT_MARKER_PK
        )
        self._marker_generation = generation

    def _write_l1_marker(self, entity_id: Any, generation: str) -> None:
        """record in this pod's L1 that ``entity_id`` is absent under ``generation``, within the table's cap.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param generation: the generation read before the L3 lookup that found nothing
        :ptype generation: str
        :return: None
        :rtype: None
        """
        if self._l1 is None or self.negative_cache_max_age is None:
            return
        self._drop_markers_of_moved_generations(generation)
        self._l1.upsert(
            _ABSENT_MARKER_TABLE,
            {
                "key": self._absent_marker_key(entity_id),
                "table_name": self.table_name,
                "generation": generation,
                "deadline": time.monotonic() + self.negative_cache_max_age.total_seconds(),
            },
            _ABSENT_MARKER_PK,
        )
        self._hold_markers_to_the_cap()

    def _hold_markers_to_the_cap(self) -> None:
        """drop this table's oldest recorded absences past :attr:`negative_cache_max_entries`.

        Oldest by when the marker was first recorded (the row's insertion order, SQLite's rowid), so a flood of
        distinct keys keeps the newest and never grows the table past the cap. The table's markers are counted by its
        key prefix to the cap plus the most one write removes (``keyed.count_at_most``), and the oldest past the cap
        are read by rowid, a page of them (``keyed.keyset_page``), and go; a write adds one at a time, so a pass at
        the cap finds one. It read them with ``ORDER BY rowid DESC ... OFFSET cap`` before (2026-11-14, no-whole-reads
        drive), which sorted every marker of the table by rowid on each write; the bounded count walks the key's
        index and stops at the bound.

        :return: None
        :rtype: None
        """
        if self._l1 is None:
            return
        cap = type(self).negative_cache_max_entries
        db = inline_l1(self._l1)
        held = run_inline(
            keyed.count_at_most(
                db,
                _ABSENT_MARKER_TABLE,
                at_most=cap + _ABSENT_MARKER_TRIM,
                order=list(_ABSENT_MARKER_PK),
                by={"table_name": self.table_name},
            )
        )
        over = min(held.count - cap, _ABSENT_MARKER_TRIM)
        if over < 1:
            return
        past = run_inline(
            keyed.keyset_page(
                db,
                _ABSENT_MARKER_TABLE,
                columns=["rowid", "key"],
                by={"table_name": self.table_name},
                order=[Sort("rowid", cast=None)],
                limit=over,
            )
        ).rows
        if past:
            self._l1.delete_many_by_id(
                _ABSENT_MARKER_TABLE, [(self.table_name, row["key"]) for row in past], _ABSENT_MARKER_PK
            )

    def _clear_l1_marker(self, entity_id: Any) -> None:
        """drop this pod's L1 absent-marker for ``entity_id``, if it holds one.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: None
        :rtype: None
        """
        if self._l1 is None or not self._negative_cache_active:
            return
        self._l1.delete_by_id(
            _ABSENT_MARKER_TABLE, (self.table_name, self._absent_marker_key(entity_id)), _ABSENT_MARKER_PK
        )

    def scan_ticket(self) -> ScanReadTicket:
        """take the ticket a scan caches its rows under; take it before the scan's first await.

        A row a scan read from L3 may be older than a write that committed, and was evicted here,
        while the scan was in flight: caching it after that eviction leaves L1 behind with nothing
        left to evict it. Pass the ticket to :meth:`write_to_cache_sync` (``read_since=``) and the
        rows are cached only while nothing of this collection changed since it was taken.

        :return: the ticket
        :rtype: ScanReadTicket
        """
        return self._l1_fence.begin_scan()

    def write_to_cache_sync(
        self,
        data: dict[str, Any],
        primary_key: str | tuple[str, ...] | None = None,
        *,
        read_since: ScanReadTicket | None = None,
    ) -> bool:
        """upsert full row into L1 cache, synchronously.

        :param data: row dict keyed by column name
        :ptype data: dict[str, Any]
        :param primary_key: override collection's pk column(s) for this
            write; ``None`` defaults to :attr:`primary_key_columns`.
            accepts either single column name (str) or tuple of column
            names (composite-pk override).
        :ptype primary_key: str | tuple[str, ...] | None
        :param read_since: for a row a read returned, the :meth:`scan_ticket` taken before that
            read; the row is cached only while nothing of this collection changed since.
            ``None`` for a row this process decided itself, which is newest by construction and is
            recorded as a change, so no read in flight caches the row it read over it.
        :ptype read_since: ScanReadTicket | None
        :return: ``True`` on successful write, ``False`` when L1 is absent or the read was overtaken
        :rtype: bool
        """
        if self._l1 is None:
            return False
        if read_since is not None and not self._l1_fence.scan_still_newest(read_since):
            return False
        pk: str | tuple[str, ...] = primary_key if primary_key is not None else self.primary_key_columns
        if read_since is None:
            # a row this process decided: every read in flight, a scan's included, read it as it
            # was before, so none of them may cache what it read over this one
            columns = (pk,) if isinstance(pk, str) else pk
            self._l1_fence.changed(tuple(str(data.get(column)) for column in columns))
        self._l1_upsert(data, pk)
        return True

    def exists_in_cache_sync(self, entity_id: Any) -> bool:
        """true iff the given entity is present in the L1 cache.

        :param entity_id: primary-key value identifying the row
        :ptype entity_id: Any
        :return: presence flag; false when L1 is absent
        :rtype: bool
        """
        if self._l1 is None:
            return False
        row = self._select_from_l1(entity_id)
        return row is not None

    def evict_from_cache_sync(self, entity_id: Any) -> bool:
        """remove a row from the L1 cache only, synchronously.

        narrower than :meth:`invalidate_cache`: drops the L1 slot for
        this pod without touching L2, without publishing a cross-pod
        invalidation, and without awaiting anything. the receiving half
        of a peer's invalidation broadcast
        (:meth:`CollectionRegistry.start_invalidation_listener`) evicts
        through here, so a read of the key in flight on this process
        does not cache what it read before the eviction. also for test
        harnesses that want to simulate an L1 eviction and exercise
        the L2 / L3 fall-through path, and for single-pod cache-
        management flows where L2 coherence is driven separately.

        :param entity_id: pk value (single-pk) or tuple of pk values
            (composite-pk) identifying the row
        :ptype entity_id: Any
        :return: ``True`` when L1 was present and the row (if any) was
            deleted; ``False`` when L1 is absent
        :rtype: bool
        """
        if self._l1 is None:
            return False
        self._evict_l1(entity_id)
        return True

    @property
    def _l1_fence(self) -> L1Fence:
        """this collection's in-process ordering of L1 writes per key (:class:`L1Fence`).

        Made on first use rather than in ``__init__``: a harness may assemble an instance without
        running ``__init__`` and still drive the write paths, and they must order their L1 writes
        all the same.

        :return: the fence
        :rtype: L1Fence
        """
        fence = self.__dict__.get("_l1_fence_state")
        if fence is None:
            fence = L1Fence()
            self.__dict__["_l1_fence_state"] = fence
        result: L1Fence = fence
        return result

    def _fence_key(self, entity_id: Any) -> tuple[str, ...]:
        """the key :attr:`_l1_fence` tracks ``entity_id`` under.

        String forms, because an invalidation arrives with the pk values as strings and must land
        on the same key a local write of the typed values took.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: the pk values' string forms, in declared order
        :rtype: tuple[str, ...]
        """
        return tuple(key_text(value) for value in self.normalize_pk(entity_id))

    async def evict_many_from_cache(self, entity_ids: Sequence[Any]) -> bool:
        """remove many rows from the L1 cache only, in one eviction: :meth:`evict_from_cache_sync` for every key at
        once.

        The receiving half of a commit's many keys (an epoch's delta file, a peer's broadcast of many rows,
        :meth:`CollectionRegistry._evict_collection_keys`): every key reaches the fence before the one delete, so a read
        in flight caches nothing the eviction overtook; from :attr:`L1_EVICT_OFF_LOOP_KEYS` keys the work runs on
        threads (:meth:`_evict_l1_many_off_loop`). Why: a key at a time cost the serving process a Python call chain a
        key (707,699 over a 12-run LSF load, reports evidence-2026-12-01-lsf-load).

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: ``True`` when L1 was present and the rows (if any) were deleted; ``False`` when L1 is absent
        :rtype: bool
        """
        if self._l1 is None:
            return False
        await self._evict_l1_many_off_loop(entity_ids)
        return True

    def _l1_holding_table(self) -> Any:
        """this collection's L1, while it holds the collection's table; ``None`` until then.

        A registry hands its L1 to every collection it builds, but only one that creates its table
        there, or whose table its owner declared, has a table to read: a collection built under a
        name of its own after the L1 was set up (a tile source's ``geo_tiles_<scope>``) had none, and
        every read of it raised ``no such table``. Every row of this table enters, leaves and is read
        from L1 through here, so until the table is there the collection reads and writes through to
        L2 and L3, as one built with no L1, and from the moment it is there L1 is used. Said once.

        :return: the backend, or ``None``
        :rtype: Any
        """
        l1 = self._l1
        has_table = getattr(l1, "has_table", None)
        if l1 is None or has_table is None or has_table(self.table_name):
            if l1 is not None and not self.__dict__.get("_l1_policy_checked"):
                self.__dict__["_l1_policy_checked"] = True
                self._refuse_evicting_unwritten_rows()
            return l1
        if not self.__dict__.get("_l1_table_absence_said"):
            self.__dict__["_l1_table_absence_said"] = True
            log.warning(
                "this collection's L1 holds no table of it: it reads and writes through to L2 and L3 "
                "until the table is created there",
                extra={"extra_data": {"table": self.table_name, "collection": type(self).__name__}},
            )
        return None

    def _evict_l1(self, entity_id: Any) -> None:
        """drop ``entity_id``'s row from this process's L1, and stop any read or write in flight caching it.

        One key through :meth:`_evict_l1_many`, the one way a row leaves this collection's L1.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        """
        self._evict_l1_many((entity_id,))

    def _evict_l1_many(self, entity_ids: Sequence[Any]) -> None:
        """drop many keys' rows from this process's L1 in one write; the one way a row leaves this collection's L1.

        Every key reaches the fence before the delete, so a pull-through that read a row before
        the eviction does not cache it after. The delete is one backend write, so the SQLite L1
        takes its write lock and commits once for every key rather than once a key. Every change
        listener hears every key after the delete, and also when the delete fails: a backend that
        deletes a row at a time (the DuckDB L1) may have dropped some keys before the failure, and
        hearing a key that did not leave only voids what the listener holds. A failed delete then
        raises unchanged.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: nothing
        :rtype: None
        """
        if not entity_ids:
            return
        fence = self._l1_fence
        if fence.watched:
            fence.changed_many(self._packed_fence_keys(entity_ids), len(entity_ids))
        else:
            # nothing held to be overtaken: the count is all a change leaves, so no key's text is made
            fence.changed_many(packed_keys.NO_KEYS, len(entity_ids))
        try:
            l1 = self._l1_holding_table()
            if l1 is not None:
                l1.delete_many_by_id(
                    self.table_name,
                    [self.normalize_pk(entity_id) for entity_id in entity_ids],
                    self.primary_key_columns,
                )
        finally:
            for entity_id in entity_ids:
                self._l1_changed(entity_id)

    async def _evict_l1_many_off_loop(self, entity_ids: Sequence[Any]) -> None:
        """:meth:`_evict_l1_many` from a coroutine: from :attr:`L1_EVICT_OFF_LOOP_KEYS` keys its work runs on threads.

        A commit of thousands of rows settles them in one delete, which held the event loop for its
        whole length (cobalt prod reports pods, 2026-11-06). So the keys' fence forms are made, and
        the rows deleted, on a worker thread; the fence hears every key on the loop before the
        delete starts, and every listener hears every key after it ends, also when it fails, in order
        on the loop with the loop's other work let run between stretches (:func:`called_in_turns`). Both
        L1 backends are built for any thread: SQLite gives each thread its own connection to the one
        in-memory database, DuckDB writes under its own lock. A cancel waits for the eviction to
        finish and is raised after, so a cancel never leaves L1 holding a row a commit replaced.
        Fewer keys are evicted on the loop, where a thread costs more than the work.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: nothing
        :rtype: None
        """
        if len(entity_ids) < self.L1_EVICT_OFF_LOOP_KEYS:
            self._evict_l1_many(entity_ids)
            return
        await _to_completion(self._evict_l1_rows_on_threads(entity_ids))

    async def _evict_l1_rows_on_threads(self, entity_ids: Sequence[Any]) -> None:
        """the work of :meth:`_evict_l1_many_off_loop`: fence on the loop, delete on a thread, listeners on the loop.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: nothing
        :rtype: None
        """
        fence = self._l1_fence
        if fence.watched:
            fence_keys = await asyncio.to_thread(self._packed_fence_keys, entity_ids, asyncio.get_running_loop())
            # every key fenced at once (no await): one change recorded, its keys one packed batch, none walked
            fence.changed_many(fence_keys, len(entity_ids))
        else:
            # nothing held to be overtaken, checked and counted with no await between: the count is all a change
            # leaves (L1Fence._record), so no key's text is made. Why: made anyway, a key's text a key twice a write
            # (the save's eviction, then the settle's) was 1.44 M _fence_key calls and 11 s of the serving process's
            # CPU in a 12-run LSF load of 722,000 rows (reports evidence-2026-12-01-lsf-load)
            fence.changed_many(packed_keys.NO_KEYS, len(entity_ids))
        try:
            l1 = self._l1_holding_table()
            if l1 is not None:
                await asyncio.to_thread(self._delete_l1_rows, l1, entity_ids)
        finally:
            # a call a key only when something listens: with none, 33,786 keys held the loop 2-3 ms for nothing. With
            # listeners, still on the loop, as they are promised, but with the loop's other work let run between
            # stretches: 33,786 keys heard by a scope snapshot's two holders held it 5-6 ms in one (2026-11-16)
            if getattr(self, "_l1_change_listeners", ()):
                await called_in_turns(entity_ids, self._l1_changed)

    async def _changed_rows_off_loop(
        self, entity_ids: Sequence[Any], rows: Sequence[dict[str, Any] | None]
    ) -> list[ChangedRow]:
        """every key's :meth:`changed_row`, in order; from :attr:`L1_EVICT_OFF_LOOP_KEYS` keys made on a worker thread.

        One change record a key, with each key value's text: 33,786 of them held the loop for tens of milliseconds
        at a commit (the WD2 bench, 2026-11-16). Pure, so a thread may make them.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :param rows: the row each write saw, in the order of ``entity_ids``, or ``None`` in a key's place
        :ptype rows: Sequence[dict[str, Any] | None]
        :return: the change records
        :rtype: list[ChangedRow]
        """
        if len(entity_ids) < self.L1_EVICT_OFF_LOOP_KEYS:
            return self._changed_rows(entity_ids, rows)
        return await asyncio.to_thread(self._changed_rows, entity_ids, rows, asyncio.get_running_loop())

    def _changed_rows(
        self,
        entity_ids: Sequence[Any],
        rows: Sequence[dict[str, Any] | None],
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> list[ChangedRow]:
        """every key's :meth:`changed_row`, in order (:meth:`_changed_rows_off_loop`); on a thread, taking turns with
        the caller's loop: 33,786 records made with none held it 11-18 ms on a Linux host with the collector held,
        10-11 ms with them (2026-12-02). The collector's walk of the new records, 30-40 ms where it runs, is one C call
        no turn shortens.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :param rows: the row each write saw, in the order of ``entity_ids``, or ``None`` in a key's place
        :ptype rows: Sequence[dict[str, Any] | None]
        :param loop: the caller's event loop, handed the thread's turns; None on the loop itself
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: the change records
        :rtype: list[ChangedRow]
        """
        pairs = zip(entity_ids, rows, strict=True)
        return [
            self.changed_row(entity_id, row)
            for entity_id, row in (pairs if loop is None else stepped(pairs, LoopTurns(loop)))
        ]

    def _packed_fence_keys(self, entity_ids: Sequence[Any], loop: asyncio.AbstractEventLoop | None = None) -> str:
        """every key's :meth:`_fence_key` text, as one packed key batch for :meth:`L1Fence.changed_many`; pure, for a
        thread, which takes turns with the caller's loop (33,786 keys' texts made at once held it 15 ms at a time under
        the default switch interval, the WD2 bench, 2026-11-16). Each text lives only until the batch is joined.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :param loop: the caller's event loop, handed the thread's turns; None off any loop
        :ptype loop: asyncio.AbstractEventLoop | None
        :return: the keys' packed batch
        :rtype: str
        """
        # made in Arrow where every key is text or an integer (a key a Python call cost 11 s over a 722,000-row LSF load,
        # reports evidence-2026-12-01-lsf-load); a key at a time for any other, exactly as before
        batch = packed_entity_keys(entity_ids, len(self.primary_key_columns))
        if batch is not None:
            return batch
        turns = LoopTurns(loop)
        texts = [packed_keys.key_text(self._fence_key(entity_id)) for entity_id in stepped(entity_ids, turns)]
        return packed_keys.packed(texts)

    def _delete_l1_rows(self, l1: Any, entity_ids: Sequence[Any]) -> None:
        """delete ``entity_ids``' rows from ``l1`` in one backend write; blocking (:meth:`_evict_l1_many_off_loop`).

        :param l1: this collection's L1, holding its table
        :ptype l1: Any
        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: nothing
        :rtype: None
        """
        l1.delete_many_by_id(
            self.table_name,
            [self.normalize_pk(entity_id) for entity_id in entity_ids],
            self.primary_key_columns,
        )

    def _l1_upsert(self, row: dict[str, Any], primary_key: str | tuple[str, ...]) -> None:
        """write one of this table's rows into L1; the one way a row of it enters or changes there.

        A large row kept off the loop (:meth:`_keeps_off_loop`) is the same write,
        :meth:`_l1_store_row` on a worker thread, and the same listeners after it.

        A row whose ``NUMERIC`` value is ``NaN`` or infinite, which an exact L1 cannot hold, is
        served from L3 alone: no L1 copy is kept, and one held under its key is dropped, so L1 never
        answers a value L3 replaced. The first such row is logged.

        :param row: the row
        :ptype row: dict[str, Any]
        :param primary_key: its key's column name, or names in declared order
        :ptype primary_key: str | tuple[str, ...]
        :return: nothing
        :rtype: None
        """
        l1 = self._l1_holding_table()
        if l1 is None:
            return
        self._l1_changed(self._l1_store_row(l1, row, primary_key))

    def _l1_store_row(self, l1: Any, row: dict[str, Any], primary_key: str | tuple[str, ...]) -> Any:
        """the backend write of :meth:`_l1_upsert`, without telling the change listeners; blocking, any thread.

        :param l1: this collection's L1, holding its table
        :ptype l1: Any
        :param row: the row
        :ptype row: dict[str, Any]
        :param primary_key: its key's column name, or names in declared order
        :ptype primary_key: str | tuple[str, ...]
        :return: the row's key (pk value, or tuple of pk values), for the listeners
        :rtype: Any
        """
        columns = (primary_key,) if isinstance(primary_key, str) else tuple(primary_key)
        key = tuple(row.get(column) for column in columns)
        entity_id = key if len(key) > 1 else key[0]
        try:
            l1.upsert(self.table_name, self._l1_kept_row(row), primary_key)
        except NonFiniteNumericError as exc:
            l1.delete_by_id(self.table_name, self.normalize_pk(entity_id), primary_key)
            # no L1 copy: every read of the row is served from L3
            slow_path(SLOW_NON_FINITE_NUMERIC_L3_READ, 1, "a row holds a NUMERIC value an exact L1 cannot hold")
            if not self.__dict__.get("_logged_non_finite_numeric"):
                self.__dict__["_logged_non_finite_numeric"] = True
                log.warning(
                    "a row holds a NUMERIC value an exact L1 cannot hold; it is served from L3 without an L1 copy",
                    extra={"extra_data": {"table": self.table_name, "key": f"{entity_id}", "error": f"{exc}"}},
                )
        return entity_id

    def _l1_kept_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """``row`` as L1 keeps it: as a read of it answers from any tier. The row unchanged here; a collection whose
        stores read a value back in another form than a write gave it answers that form, so the process that wrote
        the row reads it from its L1 as every other process reads it from L2 or L3.

        :param row: the row a write, a read or a swap keeps
        :ptype row: dict[str, Any]
        :return: the row to keep
        :rtype: dict[str, Any]
        """
        return row

    def _keeps_off_loop(self, row: dict[str, Any]) -> bool:
        """whether a read writes ``row`` into L1 on a worker thread rather than on the event loop.

        Asked where a read keeps a row (:meth:`_cache_read_in_l1`) and where a won
        compare-and-swap keeps the row it wrote (:meth:`l2_cas_mutate`). ``False`` for every row by
        default, and then the fence check and the write run on the loop with no await between them. A collection whose rows can be
        megabytes answers ``True`` for a large one, and only a collection whose row is a pure
        function of its key may: the row lands in L1 after the fence was checked, so a copy that an
        eviction or a write of the key overtook while it was written is dropped again, and for such
        a row a copy that stood for that moment was never a wrong answer.

        :param row: the row a read is about to keep
        :ptype row: dict[str, Any]
        :return: whether it is written on a worker thread
        :rtype: bool
        """
        del row
        return False

    async def _cache_read_in_l1(self, row: dict[str, Any], ticket: KeyTicket) -> None:
        """keep a row a read returned in L1 while it is still the newest this process knows (:class:`L1Fence`).

        On the event loop, the check and the write with no await between, unless
        :meth:`_keeps_off_loop` says the row is written on a worker thread: then it is written
        there, and when the key was evicted or written while it was (the fence moved past the
        read's ticket), its copy is deleted again, also on a thread, so an eviction that landed
        mid-write -- a retirement's broadcast -- never leaves the row it evicted in L1. A cancel
        waits for the write and any delete to finish, and is raised after.

        :param row: the row the read returned
        :ptype row: dict[str, Any]
        :param ticket: the read's ticket on the key, taken before its first await
        :ptype ticket: KeyTicket
        :return: nothing
        :rtype: None
        """
        if not self._l1_fence.still_newest(ticket):
            return
        if not self._keeps_off_loop(row):
            self._l1_upsert(row, self.primary_key_columns)
            return
        await _to_completion(self._l1_keep_on_threads(row, ticket))

    async def _keep_swap_off_loop(self, entity_id: Any, row: dict[str, Any]) -> None:
        """keep the row a won compare-and-swap wrote in L1 on a worker thread (:meth:`_keeps_off_loop`).

        The swap was recorded on the fence just before; a ticket taken here, with no await
        between, sees every eviction or write of the key from then on, so a copy one of them
        overtook while it was written is deleted again, as a read's is (:meth:`_cache_read_in_l1`).
        A cancel waits for the write and any delete to finish, and is raised after.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param row: the row the swap wrote
        :ptype row: dict[str, Any]
        :return: nothing
        :rtype: None
        """
        with self._l1_fence.watching(self._fence_key(entity_id), writing=False) as ticket:
            await _to_completion(self._l1_keep_on_threads(row, ticket))

    async def _l1_keep_on_threads(self, row: dict[str, Any], ticket: KeyTicket) -> None:
        """write ``row`` into L1 on a worker thread, then delete it again, on one, if the key moved on meanwhile.

        Only for a row :meth:`_keeps_off_loop` answers ``True`` for. The eviction or write that
        moved the fence may have deleted before this write landed, so the copy is deleted after it;
        the change listeners hear the key on the loop once both are done.

        :param row: the row
        :ptype row: dict[str, Any]
        :param ticket: a ticket on the key, taken when the copy was still the newest
        :ptype ticket: KeyTicket
        :return: nothing
        :rtype: None
        """
        l1 = self._l1_holding_table()
        if l1 is None:
            return
        entity_id = await asyncio.to_thread(self._l1_store_row, l1, row, self.primary_key_columns)
        if not self._l1_fence.unchanged_since(ticket):
            # overtaken while it was written: the eviction may have deleted before the write landed
            await asyncio.to_thread(self._delete_l1_rows, l1, [entity_id])
        self._l1_changed(entity_id)

    def _l1_changed(self, entity_id: Any) -> None:
        """tell every change listener that ``entity_id``'s row changed in, or left, L1.

        :param entity_id: the row's key
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        """
        # an instance a harness assembled without running __init__ has no listeners
        for listener in tuple(getattr(self, "_l1_change_listeners", ())):
            listener(entity_id)

    def add_l1_change_listener(self, listener: Callable[[Any], None]) -> Callable[[], None]:
        """call ``listener`` with a row's key whenever the row changes in, or leaves, this collection's L1.

        For a holder whose correctness depends on what L1 holds (a complete copy,
        :mod:`threetears.core.collections.complete_copy`): every row this collection writes into L1
        (a write through, a pull-through, a new entity) goes through :meth:`_l1_upsert`, and every
        eviction (a write this process settled, a peer's invalidation broadcast) through
        :meth:`_evict_l1_many`, so a listener here hears each change. It runs synchronously inside the
        change, on the event loop, and must not raise. A row a collection keeps off the loop
        (:meth:`_keeps_off_loop`, a large answer) is written on a worker thread; its listeners run on
        the loop once that write, and any delete of a copy an eviction overtook, has finished. An
        eviction of many keys on threads (:meth:`_evict_l1_many_off_loop`) calls it a key at a time, in
        order, after the delete, and lets the loop's other work run between stretches of those calls.

        :param listener: called with the row's key (pk value, or tuple of pk values)
        :ptype listener: Callable[[Any], None]
        :return: a call that removes the listener
        :rtype: Callable[[], None]
        """
        # replaced whole, never changed in place: a change being heard walks the tuple it read, whatever is added or
        # removed meanwhile (an instance a harness assembled without running __init__ starts with none)
        self.__dict__["_l1_change_listeners"] = (*self.__dict__.get("_l1_change_listeners", ()), listener)

        def remove() -> None:
            held: tuple[Callable[[Any], None], ...] = self.__dict__.get("_l1_change_listeners", ())
            if listener in held:
                at = held.index(listener)
                self.__dict__["_l1_change_listeners"] = held[:at] + held[at + 1 :]

        return remove

    @property
    def l1_backend(self) -> Any:
        """the L1 backend this collection caches in, as its registry bound it; None when it has none.

        :return: the backend
        :rtype: Any
        """
        return getattr(self, "_l1", None)

    # --- L2 cache (NATS KV, async) ---

    L2_BUCKET_SUFFIX = "collections"

    async def _ensure_kv(self) -> KvBucketLike | None:
        """lazily resolve and cache the JetStream KV bucket for L2.

        the new wrapper KV API lives on :class:`NatsKvBucket`, not on
        the bare client, so the collection holds a bucket handle
        rather than a raw client. resolution is lazy so collections
        constructed without a connected client (unit tests, L1+L3
        configurations) never touch JetStream.

        whether a collection may CREATE the shared bucket is the registry's
        :attr:`CollectionRegistry.l2_create_if_missing` decision, not this
        method's: baking a literal in here would put one deployment's
        bucket-ownership policy in the library, and ``False`` is only safe
        once the declaring identity re-declares the bucket on every NATS
        reconnect.

        :return: ready bucket handle, or ``None`` when no NATS client
            was supplied
        :rtype: KvBucketLike | None
        :raises KvError: when bucket binding fails (does NOT swallow
            -- API drift / config errors must surface, not warn)
        """
        if self._nats_client is None:
            return None
        if self._kv is None:
            self._kv = await self._nats_client.kv_bucket(
                name=self.L2_BUCKET_SUFFIX,
                create_if_missing=self._registry.l2_create_if_missing,
            )
        return self._kv

    async def _kv_to_read(self) -> KvBucketLike | None:
        """the bucket, for a read L3 can answer instead: refused at once while the connection is down.

        Asked with no connection, each read waits out its timeout before it goes to L3, and one operation makes
        several: a NATS outage then stops work a durable tier could carry. Where L2 is the store
        (:attr:`l2_is_the_store`) there is nowhere else to go, so the read is made and waits.

        :return: the bucket, or ``None`` when no NATS client was supplied
        :rtype: KvBucketLike | None
        :raises KvError: when the connection is down, or the bucket could not be bound
        """
        kv = await self._ensure_kv()
        if kv is not None and not self.l2_is_the_store and out_of_reach(kv):
            raise KvError("the NATS connection is down; L2 is not asked until it is back")
        return kv

    def l2_key(self, entity_id: Any) -> str:
        """build a grammar-safe, principal-scoped NATS KV key for given pk.

        single-pk shape: ``{scope}.{table_name}.{value}``. composite-pk
        shape: ``{scope}.{table_name}.{v1}_{v2}_...`` -- pk values
        stringified at the NATS boundary (per CLAUDE.md UUID/datetime
        border-conversion rule) and joined with ``"_"`` to form the
        **key body**.

        ``{scope}`` is the registry's :attr:`CollectionRegistry.kv_key_scope`,
        the principal this process authenticates as. Every principal
        shares one ``{ns}-collections`` bucket, so without a leading
        per-principal token the only grant expressible is
        ``$KV.{bucket}.>`` -- every key in the platform, to everyone. The
        scope is what lets the minted grant narrow to
        ``$KV.{bucket}.{scope}.>``. There is ONE tier: every key is
        scoped, always; no key is shared.

        The scope is never hashed and never derived from a sanitized
        display name. Not hashed, because an operator reading a subject
        in a grant has to be able to tell whose it is. Not
        name-derived, because the dots-to-dash sanitizer is
        non-injective, and two principals landing on one scope is
        precisely the outcome scoping exists to prevent.

        the body is constrained by the JetStream KV grammar
        (``^[-/_=.a-zA-Z0-9]+$`` per ``nats-server`` ``kv.go``): a body
        carrying a colon ``:``, a space, or any other out-of-grammar
        character is rejected with ``nats: JetStream.InvalidKeyError``.
        so the body is checked against the grammar:

        - **grammar-safe** (the common case -- UUIDs use ``-``,
          integers/postgres oids are pure digits, slugs stay in
          ``[-_a-zA-Z0-9]``): the readable body is kept verbatim, so
          every existing pk in the codebase keeps its current,
          human-readable key (backward-compatible).
        - **out-of-grammar**: the body is replaced by a **SHA-256 hex
          digest** of it -- always grammar-valid (hex is in-grammar) and
          collision-resistant (distinct bodies map to distinct digests,
          unlike a naive ``:``->``=`` replace which silently collides).

        the ``{scope}.{table_name}.`` prefix is always grammar-safe (the
        scope is checked against the stricter scope grammar at wiring
        time; table names are ``[a-z_]`` identifiers) and is never
        hashed, so it stays a readable namespace. only the body is
        conditionally hashed. the raw pk continues to round-trip through
        L1, the stored value, and the invalidation envelope, so
        reversibility is not needed.

        deterministic: the same pk always yields the same key (the
        grammar check and the digest are both pure functions of the
        stringified pk values).

        **edge case**: if a *grammar-safe* pk value naturally contains
        ``"_"`` the composite form is ambiguous with a pk value that
        contains the resulting joined substring. callers that introduce
        underscore-bearing grammar-safe pk values MUST either escape
        them before passing or override this method.

        :param entity_id: pk value (single-pk) or tuple of pk values
            in declared order (composite-pk)
        :ptype entity_id: Any
        :return: grammar-safe nats KV key, scoped by principal and table name
        :rtype: str
        :raises L2ScopeNotConfiguredError: if this collection's registry
            carries no ``kv_key_scope``. the BACKSTOP raise, not the
            primary one: :meth:`CollectionRegistry.configure` and
            :meth:`CollectionRegistry.bind_table` both refuse an L2
            client with no scope at wiring time, which is where a
            process can still fail its startup rather than dying on the
            first cache access under load. this covers the ONE path
            neither of them sees -- ``nats_client=`` passed straight to
            the constructor, which wins over the registry default and
            never calls either. deliberately NOT a :class:`KvError` -- four
            of this method's five call sites sit inside ``except
            KvError`` handlers that degrade to a warning, so a
            ``KvError`` here would leave the fleet running with L2
            silently off
        """
        scope = self._registry.kv_key_scope
        if scope is None:
            raise L2ScopeNotConfiguredError(
                f"{self.table_name}: no kv_key_scope on this collection's registry, so its L2 "
                f"keys would carry no principal segment. wire it with "
                f"registry.configure(kv_key_scope=threetears.nats.kv_key_scope_for(...))"
            )
        pk_values = self.normalize_pk(entity_id)
        body = "_".join(key_text(v) for v in pk_values)
        if not _KV_KEY_GRAMMAR.match(body):
            body = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return f"{scope}.{self.table_name}.{body}"

    async def _get_from_l2(self, entity_id: Any) -> dict[str, Any] | None:
        """read entity payload from the L2 NATS KV bucket.

        narrow exception scope: only :class:`KvError` (real transport
        failure) degrades to ``None``. programming errors
        (``AttributeError``, ``TypeError``, etc.) propagate so wrapper
        API drift surfaces loudly instead of silently warning. bucket
        *resolution* (:meth:`_ensure_kv`) is covered by this same catch,
        not just the subsequent op -- an L2 outage during first-open
        (bucket never resolved yet, e.g. right after NATS drops) is
        exactly as much a transport failure as one during an already-open
        bucket's get/put/delete, and must degrade the same way.

        An absent-marker and an expired row both read as ``None`` here: this method answers "is
        there a live row", and neither is one.

        Where L2 is this collection's only store (:attr:`l2_is_the_store`) a :class:`KvError` is
        not a miss -- there is nothing behind L2 to fall through to, and ``None`` would read as
        "the row is gone" -- so it propagates.

        :raises KvError: when L2 is the store and could not be read
        """
        lookup = await self._l2_lookup(entity_id)
        return lookup.row

    def _l2_access_key(self, entity_id: Any) -> str:
        """this pod's scoped L2 key for ``entity_id``, for a read or write of it: the one way to it.

        Every read and write of a collection's scoped L2 key takes its key from here, and only
        :meth:`delete_l2_entry` (the eviction) builds one with :meth:`l2_key` directly -- enforced by
        ``test_scoped_l2_key_choke_point``. Whatever must hold before any L2 access of a key is added here once, and
        every caller has it by construction.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: the key
        :rtype: str
        :raises L2ScopeNotConfiguredError: if this collection's registry carries no scope
        """
        return self.l2_key(entity_id)

    async def _l2_lookup(self, entity_id: Any, *, distrust_row: bool = False) -> _L2Lookup:
        """read one L2 entry and classify it: live row, fresh absent-marker, or neither.

        Same narrow exception scope as :meth:`_get_from_l2`: a :class:`KvError` degrades to a
        plain miss, which sends the caller to L3 -- except where L2 is the store
        (:attr:`l2_is_the_store`), where it propagates.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param distrust_row: answer a live row as no row, keeping the key's revision, so the
            caller reads L3 and replaces the entry at that revision (:meth:`_distrusts_l2`)
        :ptype distrust_row: bool
        :return: the classified entry
        :rtype: _L2Lookup
        """
        empty = _L2Lookup(row=None, marker=None, revision=None)
        try:
            kv = await self._kv_to_read()
            if kv is None:
                return empty
            key = self._l2_access_key(entity_id)
            # the key's LATEST message, a deletion marker included: its revision is what lets a
            # replacement -- an absent-marker, or a row seeded from L3 -- land only if nothing has
            # happened to the key since this read, where a create would also land over a write
            # that was made and then evicted in between.
            raw, latest = await kv.get_latest(key=key)
        except KvError as exc:
            # where L2 is the store this raises: no durable tier to fall back to, so an unreadable
            # store is not an absent row, and answering None would let a caller act on "gone".
            degrade_l2(
                exc,
                table=self.table_name,
                op="get",
                what="L2 cache read failed; the read goes to L3",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
            return empty
        revision = latest
        if raw is None:
            return _L2Lookup(row=None, marker=None, revision=revision)
        try:
            decoded = await self._decoded_l2_value(raw)
        except CorruptCacheEntry as exc:
            # A cache miss, not a failure. Returning None sends the caller to L3, which is
            # authoritative -- the same path a cold key takes. Failing the read instead would
            # let one poisoned key break a lookup that L3 could have answered, and returning
            # the row undecoded would hand back a string where the caller declared a datetime.
            log.warning(
                "L2 entry could not be decoded; falling through to L3",
                extra={
                    "extra_data": {
                        "entity_id": str(entity_id),
                        "table": self.table_name,
                        "column": exc.column,
                    },
                },
            )
            # keep the revision: a negative-caching collection removes the poisoned entry at it
            # rather than leaving it to send every later read to L3 too.
            return _L2Lookup(row=None, marker=None, revision=revision, stale=True)
        if isinstance(decoded, _AbsentMarker):
            return _L2Lookup(row=None, marker=decoded, revision=revision, stale=True)
        if self._row_is_expired(decoded):
            return _L2Lookup(row=None, marker=None, revision=revision, stale=True)
        if distrust_row:
            return _L2Lookup(row=None, marker=None, revision=revision, untrusted_row=True)
        return _L2Lookup(row=decoded, marker=None, revision=None)

    def _decode_l2_value(self, raw: bytes) -> dict[str, Any] | _AbsentMarker:
        """decode one L2 value of this collection: a row, or an absent-marker.

        The one decoder every read of a collection key goes through, so an absent-marker is never
        handed to a subclass :meth:`deserialize` that has no idea what it is, and an entry of another
        shape (:mod:`~threetears.core.collections.l2_shape`) is never handed to it as this one's.

        An entry whose shape tag is not this collection's -- an older release's, which carries none, or
        another shape's -- is counted and raised as :class:`L2ShapeMismatch`, a
        :class:`CorruptCacheEntry`: every read treats it as a miss, reads L3, and replaces the entry at
        the revision it read. Except where L2 is this table's record (:attr:`l2_first`): a committed row
        there exists nowhere else until the saver carries it, so it is counted and decoded as it is,
        never read as "no row" (which the saver would turn into a delete from L3).

        :param raw: the stored bytes
        :ptype raw: bytes
        :return: the rehydrated row, or the marker
        :rtype: dict[str, Any] | _AbsentMarker
        :raises CorruptCacheEntry: when a row, or a marker's generation, cannot be decoded
        :raises L2ShapeMismatch: when the entry is not this collection's shape
        """
        if raw.startswith(_ABSENT_MARKER_PREFIX):
            try:
                return _AbsentMarker(generation=raw[len(_ABSENT_MARKER_PREFIX) :].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise CorruptCacheEntry(self.table_name, "absent-marker generation", raw) from exc
        header = self._l2_shape_header
        if raw.startswith(header):
            return self.decode_row(raw[len(header) :])
        count_shape_mismatch(self.table_name)
        if self.l2_first is None:
            raise L2ShapeMismatch(self.table_name, raw)
        return self.decode_row(without_shape_header(raw))

    def decode_l2_entry(self, raw: bytes) -> dict[str, Any] | None:
        """decode one L2 entry of this collection back to its row: :meth:`encode_l2_entry` reversed.

        :param raw: the stored bytes
        :ptype raw: bytes
        :return: the row; ``None`` for a recorded absence
        :rtype: dict[str, Any] | None
        :raises L2ShapeMismatch: when the entry is not this collection's shape (an older release's, or
            another shape's)
        :raises CorruptCacheEntry: when it cannot be decoded
        """
        decoded = self._decode_l2_value(raw)
        return None if isinstance(decoded, _AbsentMarker) else decoded

    @property
    def _l2_shape_header(self) -> bytes:
        """the prefix every L2 entry of this collection opens with (:func:`shape_header`), built once.

        :return: the header
        :rtype: bytes
        """
        header: bytes | None = getattr(self, "_l2_shape_header_held", None)
        if header is None:
            header = shape_header(shape_digest(self._l2_shape_inputs()))
            self._l2_shape_header_held = header
        return header

    def _l2_shape_inputs(self) -> dict[str, Any]:
        """what this collection's L2 shape tag covers (:mod:`~threetears.core.collections.l2_shape`).

        A collection over a :class:`~threetears.core.collections.schema_backed.TableSchema` takes the
        schema's own digest (:attr:`TableSchema.l2_shape`: columns, key, row epoch, moves, codec). One
        with none -- an L1+L2-only or hand-written collection -- takes what it declares: its key, its
        :attr:`datetime_columns`, its :attr:`l2_shape_columns` where it names them, and the codec
        version. Either way :attr:`l2_shape_version` is in it, the constant a class with its own
        :meth:`serialize` raises when that codec changes what its bytes mean.

        :return: the inputs, JSON-able
        :rtype: dict[str, Any]
        """
        schema_shape = getattr(getattr(self, "schema", None), "l2_shape", None)
        if isinstance(schema_shape, bytes):
            return {"schema": schema_shape.hex(), "version": self.l2_shape_version}
        return {
            "codec": L2_CODEC_VERSION,
            "version": self.l2_shape_version,
            "key": list(self.primary_key_columns),
            "datetimes": sorted(self.datetime_columns),
            "columns": [list(column) for column in self.l2_shape_columns],
        }

    def encode_l2_entry(self, data: dict[str, Any]) -> bytes:
        """encode one row as this collection's L2 entry: its shape header, then its codec's bytes.

        The one encoder every L2 write of a row goes through, so every entry carries the tag
        :meth:`decode_l2_entry` checks: the L2 codec's boundary, as :meth:`serialize` is the row
        codec's. Anything that puts a row of this collection into L2 by hand (a tool, a test's seed)
        writes this, never :meth:`serialize`'s bytes, which every read ignores as another shape's.

        :param data: the row
        :ptype data: dict[str, Any]
        :return: the entry
        :rtype: bytes
        """
        return self._l2_shape_header + self.serialize(self._normalise_datetimes_for_write(data))

    def _decodes_off_loop(self, raw: bytes) -> bool:
        """whether a read decodes the L2 value ``raw`` on a worker thread rather than on the event loop.

        ``False`` for every value by default. A collection whose rows can be megabytes answers
        ``True`` for a large one: decoding is pure, so where it runs changes only which thread waits.

        :param raw: the stored bytes
        :ptype raw: bytes
        :return: whether it is decoded on a worker thread
        :rtype: bool
        """
        del raw
        return False

    async def _decoded_l2_value(self, raw: bytes) -> dict[str, Any] | _AbsentMarker:
        """:meth:`_decode_l2_value`, on a worker thread where :meth:`_decodes_off_loop` says so, else here.

        :param raw: the stored bytes
        :ptype raw: bytes
        :return: the rehydrated row, or the marker
        :rtype: dict[str, Any] | _AbsentMarker
        :raises CorruptCacheEntry: when a row, or a marker's generation, cannot be decoded
        """
        if self._decodes_off_loop(raw):
            return await asyncio.to_thread(self._decode_l2_value, raw)
        return self._decode_l2_value(raw)

    #: whether L2 is the only store this collection's rows have, rather than a cache of one.
    #:
    #: ``False`` by default: a durable tier stands behind L2 -- an L3 pool, a structured
    #: :class:`~threetears.core.backends.protocol.DurableStore`, an object store -- and an L2
    #: failure costs a cache miss, not the row. A collection with no durable tier (heartbeats,
    #: presence, a coordination table on a deployment with no L3) sets ``True``, and then a write
    #: or delete L2 refused raises :class:`~threetears.core.exceptions.L2WriteRefusedError` from
    #: :meth:`save_entity`, :meth:`delete` and the L2 helpers its own write paths call, and a
    #: failed L2 read raises its :class:`KvError` rather than answering "absent". ``l3_pool``
    #: alone cannot say this: several collections keep their durable tier somewhere else and
    #: leave it ``None``. A class that forces ``l3_pool`` to ``None`` must set this in its own
    #: body (``tests/enforcement/test_l2_only_collections_declare_their_store.py``).
    l2_is_the_store: bool = False

    #: the version of this class's own L2 codec, in its shape tag (:mod:`~threetears.core.collections.l2_shape`).
    #:
    #: ``0`` by default. A class that writes its own :meth:`serialize` / :meth:`deserialize` raises it when that
    #: codec changes what its bytes mean (a field renamed, a value re-encoded) and nothing it declares changed: every
    #: entry an older release wrote then reads as a miss and is refilled, with no cache clear.
    l2_shape_version: ClassVar[int] = 0

    #: the columns, ``(name, type)`` in order, of a collection with no
    #: :class:`~threetears.core.collections.schema_backed.TableSchema`, for its shape tag. A collection over a schema
    #: leaves it empty: its schema's columns are in the tag already.
    l2_shape_columns: ClassVar[tuple[tuple[str, str], ...]] = ()

    async def _save_to_l2(self, entity_id: Any, data: dict[str, Any]) -> bool:
        """write entity payload to the L2 NATS KV bucket.

        narrow exception scope: only :class:`KvError` is caught. programming errors propagate.
        bucket resolution (:meth:`_ensure_kv`) is covered by this same catch -- see
        :meth:`_get_from_l2`'s docstring for why.

        **What a refused write does depends on whether L2 is a cache or the store**
        (:attr:`l2_is_the_store`). Where a durable tier stands behind L2, it is the record and L2
        a cache of it: the failure degrades to a warning and ``False``, and the next read goes to
        that tier. Where L2 is the only store other replicas read, a write it refused is a write
        that did not happen: this pod's L1 copy of the key is dropped (it would otherwise serve a
        row no store holds) and :class:`KvError` is raised, so every save built on this -- the
        base :meth:`save_entity` and the L1+L2-only collections that write L2 themselves -- fails
        where the write did not land, as :meth:`l2_cas_mutate` already does.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param data: the row to write
        :ptype data: dict[str, Any]
        :return: ``True`` when L2 took the row; ``False`` when there is no bucket, or when a
            bucket that only caches a durable tier refused it
        :rtype: bool
        :raises L2WriteRefusedError: when L2 is this collection's store (:attr:`l2_is_the_store`)
            and refused the write
        """
        try:
            kv = await self._ensure_kv()
            if kv is None:
                return False
            key = self._l2_access_key(entity_id)
            value = self.encode_l2_entry(data)
            lifetime = self._l2_entry_lifetime(data)
            # the keyword is sent only when this table declares an expiry, so the call a
            # non-expiring collection makes is exactly the call it has always made -- a bucket
            # shim or a test double that predates per-entry lifetimes still satisfies it.
            if lifetime is None:
                await kv.put(key=key, value=value)
            else:
                await kv.put(key=key, value=value, ttl=lifetime)
        except KvError as exc:
            refused: L2WriteRefusedError | None = None
            if self.l2_is_the_store:
                self._evict_l1(entity_id)
                refused = L2WriteRefusedError(
                    f"{self.table_name} row {entity_id!s} was not saved: L2 is this collection's only store "
                    f"and refused the write ({type(exc).__name__}: {exc})"
                )
            degrade_l2(
                exc,
                table=self.table_name,
                op="put",
                what="L2 cache write failed; the next read goes to L3",
                l2_is_the_store=self.l2_is_the_store,
                refused_as=refused,
                entity_id=entity_id,
            )
            return False
        return True

    def _l2_entry_lifetime(self, row: dict[str, Any]) -> timedelta | None:
        """the server-side lifetime this row's L2 entry should carry, from its declared expiry.

        L1 drops an expired row when it reads it and the owning collection sweeps L3, which left
        L2 as the one tier with no reclamation: the shared collections bucket is opened with no
        expiry, so an expiring table's keys -- one per request for a claim, one per account or IP
        for a counter -- stayed resident in a memory-backed broker until it restarted. A row that
        declares when it expires can say so to the server, which is what this does.

        A row already past its expiry still gets the floor of one second (the finest the header
        can express) rather than no lifetime at all: it reads as absent everywhere either way, and
        the point is that it leaves.

        :param row: the row about to be written
        :ptype row: dict[str, Any]
        :return: the lifetime, or ``None`` when this table declares no expiry
        :rtype: timedelta | None
        """
        column = self.expires_at_column
        if column is None:
            return None
        expires_at = row.get(column)
        if not isinstance(expires_at, datetime):
            return None
        remaining = expires_at - datetime.now(UTC)
        return remaining if remaining >= timedelta(seconds=1) else timedelta(seconds=1)

    async def _delete_from_l2(self, entity_id: Any) -> bool:
        """delete entity payload from the L2 NATS KV bucket.

        narrow exception scope: only :class:`KvError` is caught. programming errors propagate.
        bucket resolution (:meth:`_ensure_kv`) is covered by this same catch -- see
        :meth:`_get_from_l2`'s docstring for why.

        As for :meth:`_save_to_l2`: where L2 caches a durable tier a refused delete degrades to a
        warning and ``False``; where L2 is the store (:attr:`l2_is_the_store`), the row is still
        there for every other replica, and :class:`KvError` is raised so the delete does not
        report a row gone that is not.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: whether the key was deleted; ``False`` when there is no bucket, when a bucket that
            only caches a durable tier refused the delete, or when the connection is down and the
            delete goes out on its return
        :rtype: bool
        :raises L2WriteRefusedError: when L2 is this collection's store (:attr:`l2_is_the_store`)
            and refused the delete
        """
        if self.reads_l2_first:
            # L2 is this table's record, not a cache of it: dropping a key would read as the row deleted
            self._evict_l1(entity_id)
            return False
        try:
            kv = await self._ensure_kv()
            if kv is None:
                return False
            key = self._l2_access_key(entity_id)
            if not self.l2_is_the_store and out_of_reach(kv):
                # the client keeps it and sends it when it reconnects, so a row this pod cached before the outage
                # does not outlive it; only the wait for an answer that cannot come is left out
                delete_when_back(kv, key=key, table=self.table_name, entity_id=entity_id)
                return False
            return await kv.delete(key=key)
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="delete",
                what="L2 cache delete failed",
                l2_is_the_store=self.l2_is_the_store,
                refused_as=L2WriteRefusedError(
                    f"{self.table_name} row {entity_id!s} was not deleted: L2 is this collection's only store "
                    f"and refused the delete ({type(exc).__name__}: {exc})"
                )
                if self.l2_is_the_store
                else None,
                entity_id=entity_id,
            )
            return False

    def evicts_l2(self) -> bool:
        """whether :meth:`delete_l2_entry` may delete anything here, asked once for many keys: a collection with no L3,
        an L2-first one, or one given no NATS client (whose L2 bucket :meth:`_ensure_kv` resolves to none) deletes
        none, so a receiver of many keys makes no key's call. Exactly the conditions under which
        :meth:`delete_l2_entry` returns before any I/O; with a client, each key's call runs as it always has.

        :return: ``True`` when a key's entry may be held
        :rtype: bool
        """
        return self.l3_pool is not None and not self.writes_l2_first and self._nats_client is not None

    async def delete_l2_entry(self, entity_id: Any) -> bool:
        """evict this pod's OWN scoped L2 entry for one pk, when one exists.

        The receiver-side half of cross-pod cache coherence, called by
        :class:`CollectionRegistry`'s invalidation listener. Public because that caller lives in
        another class: reaching :meth:`_delete_from_l2` from there is a cross-class private
        access, which ``SLF`` forbids repo-wide and which the underscore contract says to fix by
        promoting the api rather than exempting the caller.

        **Presence-gated, and that gate is load-bearing.** The delete after the probe is unfenced on
        purpose: a write landing between the two is either a seed read from L3 before the change's
        commit (stale; fenced, it stood until the key next changed) or this pod's own write-behind
        save (fresh; deleted, the next read is late until its commit evicts again). The eviction
        cannot tell them apart, and late heals where stale does not (boundary review 2026-12-20).
        A JetStream KV delete is a publish of
        a delete-marker message and happens UNCONDITIONALLY -- deleting an absent key still
        writes a marker. Ungated, every broadcast would write one marker per receiver for every
        entity that receiver never cached, into a memory-storage bucket with ``history=1``,
        unlimited ``max_age`` and no ``max_bytes``.

        Distinct from :meth:`_delete_from_l2`, which is the unconditional delete the write path
        uses: there the entity is being removed and a delete that raced a concurrent write must
        still land, so paying a probe first would open a window in which the racing value
        survives. Here the value is already known stale and skipping an absent key costs
        nothing.

        **Structurally a no-op when there is no L3**: a tier that is the source of
        truth is not a cache, and evicting from it is not eviction, it is deletion. An
        L1+L2-only collection has nothing to pull through from, so a key this method removed
        is a row that no longer exists -- ``HeartbeatCollection``'s pod row, a presence room's
        membership, the identity fence's generation, which fails OPEN on a missing key and
        would admit the superseded connection it exists to refuse. The staleness this eviction
        exists to prevent cannot arise there either: with no L3 there is no ``_pull_through``
        re-caching anything, and a peer principal's copy is its own truth rather than a stale
        view of somebody else's.

        **A no-op on an L2-first collection too**, for the same reason: its writes commit in L2
        (:mod:`~threetears.core.collections.l2_first`), so its L2 entry is the row, never a cache of
        it. A live epoch names the writer's scope as current and is skipped anyway; a record put back
        from the change notes after a NATS loss names no scope, and evicting by it would delete the
        rows the refiller just put back.

        Same narrow exception scope as its siblings: only :class:`KvError` (real transport
        failure, including during bucket resolution) degrades to ``False``. A
        :class:`L2ScopeNotConfiguredError` from :meth:`l2_key` is NOT a transport failure and
        propagates.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
            (composite-pk)
        :ptype entity_id: Any
        :return: whether an entry was found and deleted
        :rtype: bool
        :raises L2ScopeNotConfiguredError: if this collection's registry carries no scope
        """
        if self.l3_pool is None or self.writes_l2_first:
            return False
        try:
            kv = await self._ensure_kv()
            if kv is None:
                return False
            # the one place a scoped key is built without _l2_access_key: the eviction itself
            key = self.l2_key(entity_id)
            if await kv.get(key=key) is None:
                return False
            # unfenced: a write landing since the probe may be a stale seed, and must go (docstring above)
            return await kv.delete(key=key)
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="evict",
                what="L2 cache eviction failed",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
            return False

    # --- Subscript access (sync, transparent pull-through) ---

    async def _pull_through(self, entity_id: Any) -> dict[str, Any] | None:
        """Async pull-through: L2 -> L1, then L3 -> L1+L2. Returns the data or None.

        An expired row is absent at every tier, L3's included. When negative caching is on, the
        table's write generation is read FIRST -- before L2 and before L3 -- and this pod's L1
        absent-marker answers ``None`` only when stamped with that generation. A full miss is then
        recorded under it in L1, never in L2. Because every committed write advances the
        generation, a marker recorded from an L3 read that predated a write carries a generation
        that write already moved past, and never answers again.

        The row is cached in L1 only while no write of the key began, and no eviction of it
        landed, in this process since the read started (:class:`L1Fence`): either means the row
        read may already be older than what L2 or L3 holds.
        """
        with self._l1_fence.watching(self._fence_key(entity_id), writing=False) as ticket:
            found = await self._pull_through_watched(entity_id, ticket)
        return found

    async def _pull_through_watched(self, entity_id: Any, ticket: KeyTicket) -> dict[str, Any] | None:
        """the pull-through itself, under the read's ticket on the key.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param ticket: the read's ticket, taken before its first await
        :ptype ticket: KeyTicket
        :return: the row, or ``None`` when no tier holds a live one
        :rtype: dict[str, Any] | None
        """
        generation: str | None = None
        #: why the generation could not be read, when a source could not answer: every miss then reads L3
        unread: str | None = None
        if self._negative_cache_active:
            generation, unread = await self._current_generation()
            if generation is not None and self._l1_marker_matches(entity_id, generation):
                log.debug(
                    "absence served from an L1 marker",
                    extra={"extra_data": {"entity_id": str(entity_id), "table": self.table_name}},
                )
                record_tier_read(self.table_name, ReadTier.L1)
                return None
        # a table or a key prefix dropped in this process leaves its own L2 entries untrusted until each is
        # read through from L3 again; the drop sequence says whether another drop landed during this read.
        drops_before = self._l2_drop_seq
        lookup = await self._l2_lookup(entity_id, distrust_row=self._distrusts_l2(entity_id))
        if self._nats_client is not None:
            # the cache family's L2 hit or miss (threetears.core.eviction), under the one bucket every collection
            # shares; a collection with no L2 asked none
            (HITS if lookup.row is not None else MISSES).labels(tier=Tier.L2.value, name=_L2_KIND).inc()
        if lookup.row is not None:
            record_tier_read(self.table_name, ReadTier.L2)
            if self._l1 is not None:
                await self._cache_read_in_l1(lookup.row, ticket)
            return lookup.row
        if self.reads_l2_first:
            # L2 is the record a pod reads: complete, so a miss is an absence; never L3
            await self._l2_first_miss(entity_id, lookup)
            return None
        if unread is not None:
            # no recorded absence may answer while the generation is unread, so this read asks L3
            slow_path(SLOW_NO_GENERATION_L3_READ, 1, unread)
        pg_data, tier = await self.fetch_from_store_with_tier(entity_id)
        record_tier_read(self.table_name, tier)
        if pg_data is not None and self._row_is_expired(pg_data):
            pg_data = None
        if pg_data is not None:
            pg_data = await self._seed_l2_from_store(entity_id, pg_data, lookup.revision, ticket)
        elif generation is not None:
            # recorded in this pod's L1 only. L2 is told nothing, but an entry there no read may
            # answer with -- an older release's marker, an expired row, an undecodable entry -- is
            # removed at the revision read, so a writer's value since stands.
            self._write_l1_marker(entity_id, generation)
            if lookup.stale and lookup.revision is not None:
                await self._delete_l2_at(entity_id, lookup.revision)
        elif (lookup.untrusted_row or lookup.stale) and lookup.revision is not None:
            # L3 holds no row and L2 held one this read did not trust: it is the stale entry of a
            # row deleted since, and nothing else will ever remove it. So is an entry no read may
            # answer with -- an older release's, or another shape's (l2_shape), an expired row, an
            # undecodable entry -- removed at the revision read, so a writer's value since stands.
            await self._delete_l2_at(entity_id, lookup.revision)
        if drops_before > 0 and lookup.revision is not None:
            # the key is trusted again once L2 no longer holds what this read distrusted: it held
            # no live row, or the entry has moved on -- this read's own replacement of it, or a
            # writer's since.
            replaced = not lookup.untrusted_row or await self._l2_moved_since(entity_id, lookup.revision)
            if replaced and drops_before == self._l2_drop_seq:
                self._remember_read_through(self._fence_key(entity_id), drops_before)
        return pg_data

    async def _l2_moved_since(self, entity_id: Any, revision: int) -> bool:
        """whether this pod's L2 key for ``entity_id`` has had any message since ``revision``.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param revision: the revision of the key's latest message as an earlier read found it
        :ptype revision: int
        :return: ``True`` when the key's latest message is a later one; ``False`` when it is not,
            or L2 could not be read
        :rtype: bool
        """
        moved = False
        try:
            kv = await self._kv_to_read()
            if kv is not None:
                _, latest = await kv.get_latest(key=self._l2_access_key(entity_id))
                moved = latest != revision
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="get",
                what="L2 read after replacing a distrusted entry failed; the key stays distrusted",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
        return moved

    @property
    def _table_drops(self) -> int:
        """how many times this table has been dropped in this process (:meth:`drop_cached_table`).

        :return: the count
        :rtype: int
        """
        count: int = self.__dict__.get("_table_drop_count", 0)
        return count

    @property
    def _l2_drop_seq(self) -> int:
        """how many drops (of the table, or of key prefixes) this process has made of this table: each one's sequence.

        :return: the latest drop's sequence; 0 before any
        :rtype: int
        """
        seq: int = self.__dict__.get("_l2_drop_seq_value", 0)
        return seq

    def _next_l2_drop(self) -> int:
        """a new drop's sequence.

        :return: it
        :rtype: int
        """
        seq = self._l2_drop_seq + 1
        self.__dict__["_l2_drop_seq_value"] = seq
        return seq

    @property
    def _l2_read_through(self) -> dict[tuple[str, ...], int]:
        """the keys read through from L3 since this table was last dropped in this process, oldest first, each with
        the drop sequence it was read through at (a key under a prefix dropped later is distrusted again).

        An insertion-ordered mapping, bounded by :attr:`L2_READ_THROUGH_LIMIT`
        (:meth:`_remember_read_through`). Made on first use, as :attr:`_l1_fence` is, for an
        instance a harness assembled without running ``__init__``.

        :return: the keys, as the pk values' string forms, each onto its sequence
        :rtype: dict[tuple[str, ...], int]
        """
        keys: dict[tuple[str, ...], int] = self.__dict__.setdefault("_l2_read_through_keys", {})
        return keys

    def _remember_read_through(self, key: tuple[str, ...], seq: int) -> None:
        """trust ``key``'s L2 entry again, as of drop ``seq``, forgetting the oldest such key once the limit is reached.

        A forgotten key is distrusted again, which costs it one more read through L3 and nothing
        else: the safe direction, so a bound costs no correctness.

        :param key: the key, as the pk values' string forms
        :ptype key: tuple[str, ...]
        :param seq: the drop sequence the read through began at, no drop landing during it
        :ptype seq: int
        :return: nothing
        :rtype: None
        """
        remembered = self._l2_read_through
        remembered.pop(key, None)
        remembered[key] = seq
        while len(remembered) > self.L2_READ_THROUGH_LIMIT:
            del remembered[next(iter(remembered))]

    def _distrusts_l2(self, entity_id: Any) -> bool:
        """whether a live L2 row for ``entity_id`` may be older than L3 because the table was dropped here.

        A table is dropped when this process cannot say which of its rows changed
        (:meth:`CollectionRegistry.drop_table`). Its L2 entries are keyed under this principal's
        own scope, so a row a missed broadcast should have evicted is still there, and a
        pull-through that trusted it would put the stale row straight back into L1. The entries
        cannot be deleted as a set: that needs a listing of the bucket, which a pod's grant does
        not carry. So after a drop each key is distrusted until this process has read it through
        from L3 once, which replaces the entry at the revision it was read at.

        Never where L2 may be AHEAD of L3 -- a write-behind table, or one whose rows a
        compare-and-swap orders -- because reading L3 there would put an older row over a newer
        one; and never where there is no L3 to read.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: ``True`` when a live L2 row for the key must be read past
        :rtype: bool
        """
        if (
            self.l2_first is not None
            or self.l3_pool is None
            or self._declares_deferred_l3_writes
            or self.persists_l2_order
        ):
            return False
        key = self._fence_key(entity_id)
        seen = self._l2_read_through.get(key)
        if self._table_drops > 0 and seen is None:
            return True
        dropped = self._dropped_prefix_at(key)
        return dropped > 0 and (seen is None or seen < dropped)

    async def _delete_l2_at(self, entity_id: Any, revision: int) -> None:
        """delete this pod's L2 entry for ``entity_id`` only if nothing has happened to the key since ``revision``.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param revision: the revision of the key's latest message as the read found it
        :ptype revision: int
        :return: nothing
        :rtype: None
        """
        if self.reads_l2_first:
            return
        try:
            kv = await self._ensure_kv()
            if kv is not None:
                await kv.delete(key=self._l2_access_key(entity_id), revision=revision)
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="delete",
                what="L2 delete of an entry L3 no longer holds failed; the next read asks L3 again",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )

    def drop_cached_table(self) -> int | None:
        """drop every row of this table from this process's caches; the table-wide form of an eviction.

        Called by :meth:`CollectionRegistry.drop_table` when this process cannot say which row
        changed. A read or write in flight does not cache what it read before the drop (the fence
        hears every key), and every L1 change listener hears each row go. This process's own L2
        entries for the table stop being trusted until each is read through from L3 again
        (:meth:`_distrusts_l2`). Nothing is broadcast: the rows did not change, this process only
        lost track of which did.

        **Off the loop** (SQ1 audit item 4a; Pace said yes 2026-11-15). On the loop the drop held it
        for its whole walk and delete: 2.3 ms at 1k rows, 22 ms at 10k, 276 ms at 100k
        (``scratchpad/sq1/bench1.log``). From a coroutine it now announces the drop on the loop
        (the fence, the L2 distrust, and the table's *dropping* count, under which
        :meth:`_select_from_l1` answers a miss for every key, so no row of the table is served
        from L1 once the drop is announced) and deletes on a thread: one ``DELETE`` with no
        ``WHERE`` (SQLite's truncate optimization) when nothing listens, else the keys walked
        page by page and deleted in one write, then each listener told on the loop. A row
        cached while the drop runs was read after it was announced, so it is current whether the
        delete takes it or not. The SQLite L1 is a WAL file (:mod:`~threetears.core.cache.l1_file`),
        so the loop's other reads never wait on the delete. :meth:`table_drops_settled` waits for it.
        With no running loop (a synchronous caller) the drop runs here, as before.

        :return: how many rows left L1 when the drop ran here; ``None`` when it runs on a thread
        :rtype: int | None
        """
        self.__dict__["_table_drop_count"] = self._table_drops + 1
        self._next_l2_drop()
        self._l2_read_through.clear()
        # the table's drop distrusts every key: the prefixes dropped before it are covered, and forgotten
        self.__dict__.pop("_l2_distrusted_prefixes", None)
        self._l1_fence.changed_all()
        l1 = self.l1_backend
        if l1 is None or (hasattr(l1, "has_table") and not l1.has_table(self.table_name)):
            return 0
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # NOSILENT: a synchronous caller; the drop runs here
            loop = None
        if loop is None:
            columns = self.primary_key_columns
            keys = [tuple(row[column] for column in columns) for row in self._l1_keys(l1, columns)]
            self._evict_l1_many([key if len(key) > 1 else key[0] for key in keys])
            return len(keys)
        self.__dict__["_l1_drops_in_flight"] = self._l1_drops_running + 1
        task = loop.create_task(self._drop_l1_table_on_a_thread(l1))
        # replaced whole, never changed in place: table_drops_settled gathers the snapshot it read
        held: frozenset[asyncio.Task[int]] = self.__dict__.get("_l1_drop_tasks", frozenset())
        self.__dict__["_l1_drop_tasks"] = held | frozenset((task,))
        task.add_done_callback(self._forget_l1_drop)
        return None

    def _forget_l1_drop(self, task: asyncio.Task[int]) -> None:
        """a finished table drop leaves the running ones (:meth:`drop_cached_table`'s done callback).

        :param task: the drop that finished
        :ptype task: asyncio.Task[int]
        :return: nothing
        :rtype: None
        """
        held: frozenset[asyncio.Task[int]] = self.__dict__.get("_l1_drop_tasks", frozenset())
        self.__dict__["_l1_drop_tasks"] = held - frozenset((task,))

    async def drop_cached_prefixes(self, prefixes: Sequence[Mapping[str, str]]) -> int:
        """drop from this process's caches every row under each of ``prefixes``, and no other: the keyed form of
        :meth:`drop_cached_table` for a change that names the key slices it reached (a load from files, a key-prefix
        delete, decision 23 of ``docs/design-pod-delta-files.md``).

        Why not the whole table: a load of one state's slice dropped every state's cached rows in every process, so
        each read after it went to L3 for rows no write touched. Now the keys L1 holds under each prefix are read from
        L1 by the prefix, along the key's index, on a thread, and evicted as any eviction is
        (:meth:`_evict_l1_many_off_loop`: fenced, deleted in one write on a thread, each listener told). A read in
        flight of a key under the prefix is fenced by the prefix before anything awaits (:meth:`L1Fence
        .changed_under`), and this process's L2 entries under it are distrusted until each is read through from L3
        once (:meth:`_distrusts_l2`), the prefixes indexed by their shape so a read asks one lookup a shape. Nothing is
        broadcast: the rows did not change here.

        **Off the loop** (0.95.0 copy audit): the L1 key reads and the eviction ran on the loop (334.7 ms for a
        100,000-row prefix of 200,000, 2026-11-23); now 2.8 ms the longest turn.

        **A prefix that does not lead the key is refused** (decision 34): an older writer's partition, which no writer
        names now that old and new versions never run side by side (pods scale to zero, upgrade, scale up). L1 has no
        index to read it by, and walking every key L1 holds was a whole read; dropping the table's L1 a whole drop.
        Such a clear raises :class:`PrefixNotLeadingError`, counted
        (``threetears_collection_prefix_drops_refused_total``) and logged at ERROR, before anything is fenced, distrusted
        or read.

        :param prefixes: each prefix, its columns (the table's own) and their values as text (``key_text``)
        :ptype prefixes: Sequence[Mapping[str, str]]
        :return: how many rows left L1
        :rtype: int
        :raises ValueError: when a prefix names a column the table does not have in its key
        :raises PrefixNotLeadingError: when a prefix does not lead the key (nothing is dropped)
        """
        columns = list(self.primary_key_columns)
        fence = self._l1_fence
        positioned: list[tuple[tuple[int, str], ...]] = []
        for prefix in prefixes:
            unknown = sorted(set(prefix) - set(columns))
            if unknown or not prefix:
                raise ValueError(f"{self.table_name}: a prefix names its key's columns {columns}, got {dict(prefix)}")
            at = tuple(sorted((columns.index(column), str(value)) for column, value in prefix.items()))
            if [index for index, _ in at] != list(range(len(at))):
                self._refuse_prefix(prefix)
            positioned.append(at)
        for at in positioned:
            fence.changed_under(at)
        if not positioned:
            return 0
        seq = self._next_l2_drop()
        # each prefix's shape (its key positions) onto its values, each onto the drop that distrusted it last; replaced
        # whole, never changed in place, so a read checking it mid-change sees one snapshot. A shape's values grow
        # with the prefixes dropped since the table's last drop, so each is a HashedMap: a prefix added costs log n
        distrusted: Mapping[tuple[int, ...], Mapping[tuple[str, ...], int]] = self.__dict__.get(
            "_l2_distrusted_prefixes", EMPTY
        )
        for at in positioned:
            shape = tuple(index for index, _ in at)
            values = with_entry(distrusted.get(shape, hashed_map()), tuple(value for _, value in at), seq)
            distrusted = with_entry(distrusted, shape, values)
        self.__dict__["_l2_distrusted_prefixes"] = distrusted
        l1 = self._l1_holding_table()
        if l1 is None:
            return 0
        keys = await asyncio.to_thread(self._l1_keys_under, l1, prefixes)
        await self._evict_l1_many_off_loop(keys)
        return len(keys)

    def _refuse_prefix(self, prefix: Mapping[str, str]) -> NoReturn:
        """refuse a slice clear whose prefix does not lead the key (:meth:`drop_cached_prefixes`): counted, said at
        ERROR, raised.

        :param prefix: the prefix
        :ptype prefix: Mapping[str, str]
        :raises PrefixNotLeadingError: always
        """
        refused = PrefixNotLeadingError(self.table_name, prefix)
        _refused_prefix_drops().labels(table=self.table_name).inc()
        log.error(
            "a slice clear named a key prefix that does not lead the table's key: refused, nothing dropped "
            "(decision 34: no older writer runs beside this one)",
            extra={
                "extra_data": {
                    "table": self.table_name,
                    "prefix": refused.prefix,
                    "key": list(self.primary_key_columns),
                }
            },
        )
        raise refused

    def _l1_keys_under(self, l1: Any, prefixes: Sequence[Mapping[str, str]]) -> list[Any]:
        """the keys L1 holds under each prefix, each leading the key (:meth:`drop_cached_prefixes` refused any
        other), read along the key's index by the prefix. Blocking: run it on a thread.

        :param l1: the L1 holding the table
        :ptype l1: Any
        :param prefixes: the prefixes
        :ptype prefixes: Sequence[Mapping[str, str]]
        :return: the keys, each once (a value single-pk, a tuple else)
        :rtype: list[Any]
        """
        columns = list(self.primary_key_columns)
        db = inline_l1(l1)
        order = [Sort(column, cast=None) for column in columns]
        found: list[tuple[Any, ...]] = []
        for prefix in prefixes:
            lead = self._leading_key(len(prefix))
            values = [prefix[column] for column in lead]
            found.extend(
                tuple(row[column] for column in columns)
                for row in run_inline(
                    keyed.keyset_rows(
                        db,
                        self.table_name,
                        columns=columns,
                        by=dict(zip(lead, values, strict=True)),
                        order=order,
                        page=L1_KEY_PAGE,
                    )
                )
            )
        return list(dict.fromkeys(key if len(key) > 1 else key[0] for key in found))

    def _leading_key(self, width: int) -> KeyColumns:
        """the key's first ``width`` columns: the columns a key prefix of that width names.

        :param width: how many
        :ptype width: int
        :return: the columns, in key order
        :rtype: KeyColumns
        """
        return tuple(self.primary_key_columns[:width])

    def distrusted_prefixes(self) -> dict[tuple[int, ...], int]:
        """each shape of key prefix (its key positions) this process distrusts L2 under since the table's last drop,
        onto how many prefixes of it: what a read is checked against, one lookup a shape (:meth:`_dropped_prefix_at`),
        and what a table drop forgets. A slice clear's log counts them (the registry's ``drop_partitions``), so a
        growing count of prefixes held is seen.

        :return: each shape, onto its prefixes' count; empty when none is distrusted
        :rtype: dict[tuple[int, ...], int]
        """
        distrusted: Mapping[tuple[int, ...], Mapping[tuple[str, ...], int]] = self.__dict__.get(
            "_l2_distrusted_prefixes", EMPTY
        )
        return {shape: len(values) for shape, values in distrusted.items()}

    def _dropped_prefix_at(self, key: tuple[str, ...]) -> int:
        """the latest drop of a prefix :meth:`drop_cached_prefixes` dropped in this process that ``key`` lies under: one
        lookup a prefix shape (a table's loads name one or two), never one a prefix.

        :param key: the key, as the pk values' string forms
        :ptype key: tuple[str, ...]
        :return: that drop's sequence; 0 when none holds it
        :rtype: int
        """
        distrusted: Mapping[tuple[int, ...], Mapping[tuple[str, ...], int]] = self.__dict__.get(
            "_l2_distrusted_prefixes", EMPTY
        )
        latest = 0
        for shape, values in distrusted.items():
            if shape[-1] < len(key):
                latest = max(latest, values.get(tuple(key[index] for index in shape), 0))
        return latest

    @property
    def _l1_drops_running(self) -> int:
        """how many table drops of this collection are deleting on a thread now (:meth:`drop_cached_table`).

        :return: the count; while above zero every L1 read of the table is a miss
        :rtype: int
        """
        return int(self.__dict__.get("_l1_drops_in_flight", 0))

    async def table_drops_settled(self) -> int:
        """wait for every table drop running on a thread to finish.

        :return: how many rows they took from L1
        :rtype: int
        """
        drops = tuple(self.__dict__.get("_l1_drop_tasks", ()))
        return sum(await asyncio.gather(*drops)) if drops else 0

    async def _drop_l1_table_on_a_thread(self, l1: Any) -> int:
        """the delete of :meth:`drop_cached_table`, on a thread; the listeners after it, on the loop.

        :param l1: this collection's L1, holding its table
        :ptype l1: Any
        :return: how many rows left L1
        :rtype: int
        """
        listening = bool(getattr(self, "_l1_change_listeners", ()))
        keys: list[Any] = []
        try:
            if listening or not hasattr(l1, "delete_all"):
                keys = await _completed(asyncio.to_thread(self._walk_and_delete_l1_table, l1))
                dropped = len(keys)
            else:
                dropped = await _completed(asyncio.to_thread(l1.delete_all, self.table_name))
        finally:
            self.__dict__["_l1_drops_in_flight"] = self._l1_drops_running - 1
        for start in range(0, len(keys), L1_KEY_PAGE):
            for entity_id in keys[start : start + L1_KEY_PAGE]:
                self._l1_changed(entity_id)
            # a turn for the loop between pages of listeners: 100k keys are many calls
            await asyncio.sleep(0)
        return dropped

    def _walk_and_delete_l1_table(self, l1: Any) -> list[Any]:
        """every key of the table, walked page by page along its key, then deleted in one write; blocking.

        :param l1: this collection's L1, holding its table
        :ptype l1: Any
        :return: the keys deleted (pk value, or tuple of pk values)
        :rtype: list[Any]
        """
        columns = self.primary_key_columns
        keys = [tuple(row[column] for column in columns) for row in self._l1_keys(l1, columns)]
        entity_ids = [key if len(key) > 1 else key[0] for key in keys]
        if entity_ids:
            self._delete_l1_rows(l1, entity_ids)
        return entity_ids

    def _l1_keys(self, l1: Any, columns: KeyColumns) -> list[dict[str, Any]]:
        """every key this collection's L1 table holds, read page by page in key order.

        Why pages (2026-11-14, no-whole-reads drive): this was one ``SELECT <key> FROM <table>`` of the process's
        cache; the drop must hear every row go (each change listener, each fence key), so it still visits every key,
        but each statement reads :data:`L1_KEY_PAGE` keys along the table's primary key (:func:`keyed.keyset_rows`), as every other read of a
        table does. The keys are gathered first and evicted in the one write, as before.

        :param l1: the L1 backend holding the table (SQLite, or the DuckDB L1)
        :ptype l1: Any
        :param columns: the primary key's columns
        :ptype columns: KeyColumns
        :return: the keys, as rows of the key's columns
        :rtype: list[dict[str, Any]]
        """
        db = inline_l1(l1)
        # uncast: each page binds the last row's own value, typed by the column (SQLite has no ``::`` casts)
        order = [Sort(column, cast=None) for column in columns]
        return run_inline(
            keyed.keyset_rows(db, self.table_name, columns=list(columns), by={}, order=order, page=L1_KEY_PAGE)
        )

    async def _seed_l2(self, entity_id: Any, stored: dict[str, Any], revision: int) -> bool:
        """put a row read from L3 into L2 only if nothing has happened to the key since it was read.

        The one way a read path moves a row from L3 into L2. A row read from L3 is only as new as
        the moment the query ran. A writer whose ``save_entity`` committed and put its row into L2
        after that moment holds a NEWER value, and an unconditional put from the read would land
        the older row over it: every reader on every replica is then served the older value until
        the next write or the entry's lifetime -- the write was correct and every reader wrong. On
        a collection whose rows :meth:`l2_cas_mutate` orders it is worse: the next swap builds on
        the older row and persists over the newer one.

        A create-if-absent is not enough. The save's broadcast makes every peer in its scope delete
        the key it just wrote, so the key can be empty again by the time the read seeds, and a
        create lands there. So the seed is written at ``revision`` -- the revision of the key's
        latest message, a deletion marker included, read BEFORE the L3 query
        (:meth:`~threetears.nats.NatsKvBucket.get_latest`) -- and lands only while the key's
        history is exactly as the read found it. Any write or deletion since refuses it.

        A transport failure writes nothing, so nothing is out of order; it degrades to a warning
        as every L2 write on a three-tier read path does.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param stored: the live row read from L3
        :ptype stored: dict[str, Any]
        :param revision: the key's latest revision as read before the L3 query; ``0`` when the key
            had no message at all
        :ptype revision: int
        :return: whether the key changed since it was read, so this row was not written
        :rtype: bool
        """
        superseded = False
        try:
            kv = await self._ensure_kv()
            if kv is not None:
                key = self._l2_access_key(entity_id)
                payload = self.encode_l2_entry(stored)
                lifetime = self._l2_entry_lifetime(stored)
                timed = {} if lifetime is None else {"ttl": lifetime}
                superseded = await kv.update(key=key, value=payload, revision=revision, **timed) is None
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="seed",
                what="L2 seed from L3 failed; the next read asks L3 again",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
        if superseded:
            log.debug(
                "L2 seed from L3 lost to a write made since the read; the newer state stands",
                extra={"extra_data": {"entity_id": str(entity_id), "table": self.table_name}},
            )
        return superseded

    async def _seed_l2_from_store(
        self, entity_id: Any, stored: dict[str, Any], revision: int | None, ticket: KeyTicket
    ) -> dict[str, Any]:
        """seed L2 and L1 with a row a pull-through read from L3, answering with whatever is newest.

        :meth:`_seed_l2` decides whether the row reaches L2. When the key changed since the read
        and holds a live value, that value is newer than anything L3 returned, so it is what this
        read answers and what L1 keeps; answering with the L3 row would hand this caller the value
        every other reader has already moved past.

        When the key changed and holds no live value, a writer deleted it -- a save whose own L2
        write was refused, or an invalidation -- so the L3 row may predate that write. It is
        answered, as the value at the moment of the read, and not cached anywhere.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param stored: the live row read from L3
        :ptype stored: dict[str, Any]
        :param revision: the key's latest revision as the lookup found it, or ``None`` when L2
            could not be read -- in which case L2 is left alone
        :ptype revision: int | None
        :param ticket: the read's ticket on the key; L1 takes the row only while it is still newest
        :ptype ticket: KeyTicket
        :return: the row this read answers with -- the seeded one, or the newer one that beat it
        :rtype: dict[str, Any]
        """
        answer = stored
        cacheable = True
        if revision is not None and await self._seed_l2(entity_id, stored, revision):
            current = await self._l2_lookup(entity_id)
            if current.row is not None:
                answer = current.row
            else:
                cacheable = False
        if cacheable and self._l1 is not None:
            await self._cache_read_in_l1(answer, ticket)
        return answer

    def _resolve_row(self, entity_id: Any) -> dict[str, Any]:
        """Get row from L1, pulling through L2/L3 on miss. Raises KeyError if not found.

        The first read expires, and goes to :meth:`_select_from_l1` directly rather
        than through :meth:`get_row_sync`. This method repairs a miss by pulling
        through, which is what earns it the bound; ``get_row_sync`` is a reporting
        read and does not expire, so borrowing it here would return the stale row
        and return it forever -- ``collection[id]`` never reaches the pull-through
        below, whatever max age the collection configured, while ``get()`` beside
        it refreshes. The re-read after the pull-through does NOT expire: it was
        just written. The read is counted against the tier that answered it, L1 included.
        """
        row = self._select_from_l1(entity_id, expiring=True)
        if row is not None:
            record_tier_read(self.table_name, ReadTier.L1)
            return row
        data = sync_await(self._pull_through(entity_id))
        if data is None:
            raise KeyError(f"{self.table_name}[{entity_id!r}]: entity not found")
        # If L1 exists, re-read from it (the pull-through populated it)
        if self._l1 is not None:
            row = self.get_row_sync(entity_id)
            if row is not None:
                return row
        # No L1 — return the data directly from pull-through
        return data

    def _row_to_write(self, entity_id: Any) -> dict[str, Any]:
        """The whole row a field write starts from: this worker's, else pulled through L2/L3 as a read is.

        A field is written as its whole row (:meth:`_async_propagate_write`), so the row must be had first.
        Reading it the way :meth:`_resolve_row` does keeps one rule for both subscripts: a row this worker
        never read is fetched, and a row no tier holds raises, never a write that vanishes.

        :raises KeyError: when no tier holds the row
        """
        row = self.get_row_sync(entity_id)
        if row is not None:
            return row
        return dict(self._resolve_row(entity_id))

    def __getitem__(self, key: Any) -> Any:
        """Subscript read with transparent three-tier pull-through.

        collection[entity_id]          -> EntityT
        collection[entity_id, "field"] -> field value

        On L1 miss, transparently pulls data through L2/L3 into L1
        via a background event loop. Raises KeyError only if the entity
        doesn't exist in any tier.
        """
        if isinstance(key, tuple):
            entity_id, field = key
            # Straight to the repairing read, not through ``get_field_sync`` first.
            # That is a reporting read and does not expire, so a stale row still
            # holding the field answered here and the bound never applied to
            # ``collection[id, "field"]``. Resolving first is also one L1 read
            # rather than two, and the outcomes are otherwise identical -- a row
            # without the field raises below either way.
            row = self._resolve_row(entity_id)
            result = row.get(field, MISSING)
            if result is MISSING:
                raise KeyError(f"{self.table_name}[{entity_id!r}, {field!r}]: field not found")
            return result
        entity_id = key
        row = self._resolve_row(entity_id)
        entity = self._entity_from_read(entity_id, row)
        entity.original_date_updated = row.get("date_updated")
        return entity

    def _entity_from_read(self, entity_id: Any, row: dict[str, Any]) -> EntityT:
        """build the entity a read answers with, from L1's copy when the read cached one.

        A loaded entity holds its own row and writes no tier (:class:`BaseEntity`), so the read
        alone decides what L1 holds: when it declined to cache (:class:`L1Fence`: a write or
        eviction of the key overlapped it), L1 is left without the row. When L1 holds the row
        after the read, the entity is built from that copy.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param row: the row the read returned
        :ptype row: dict[str, Any]
        :return: the entity
        :rtype: EntityT
        """
        cached = self._select_from_l1(entity_id)
        entity: EntityT = self.entity_class(cached if cached is not None else row, is_new=False, collection=self)
        return entity

    def __setitem__(self, key: Any, value: Any) -> None:
        """Subscript write with three-tier propagation.

        collection[entity_id] = data_dict       -> write full entity
        collection[entity_id, "field"] = value   -> write single field

        Writes to L1 synchronously. The rest is non-blocking (fire-and-forget
        on the background event loop) and follows :meth:`save_entity`'s
        contract: L3 first, then L2 as a compare-and-swap at the revision read
        before the L3 write, L1 kept only when L2 took the row, then the
        broadcast (:meth:`_async_propagate_write`). A collection that defers
        its L3 writes writes L2 first and buffers the L3 write for a later
        flush.

        A row the database completes (:meth:`columns_decided_by_store`) is read back from L3 once
        the write commits, and that is what L2 and L1 keep. On a write-behind collection there is
        nothing to read back before L2 takes the row, so such an assignment raises ``ValueError``
        before L1 takes it.

        Refused on a collection that caches absences: the fire-and-forget write has no caller to
        tell when its write generation failed to advance, and an unadvanced generation keeps an
        absence recorded before the write answering. Use :meth:`save_entity`.
        """
        if self._negative_cache_writes_advance:
            raise TypeError(
                f"{type(self).__name__} caches absences; subscript writes cannot report a write "
                f"generation they failed to advance. use save_entity()"
            )
        if isinstance(key, tuple):
            entity_id, field = key
            # the row this worker holds, or the one the store holds: a field written on a worker that
            # never read the row was once dropped there with no word, since only a cached row was written
            current = self._row_to_write(entity_id)
            if self._defers_l3_writes:
                self._refuse_store_decided_assignment({**current, field: value})
            if self.set_field_sync(entity_id, field, value):
                current = self.get_row_sync(entity_id) or {**current, field: value}
            else:
                current = {**current, field: value}
            self._propagate_write(entity_id, current)
        else:
            entity_id = key
            if not isinstance(value, dict):
                raise TypeError(f"collection[id] = value requires a dict, got {type(value).__name__}")
            if self._defers_l3_writes:
                self._refuse_store_decided_assignment(value)
            self.write_to_cache_sync(value)
            self._propagate_write(entity_id, value)

    def _refuse_store_decided_assignment(self, row: dict[str, Any]) -> None:
        """refuse a write-behind assignment whose row, as propagation sends it, the database completes.

        Checked before L1 takes the row, on the row :meth:`_async_propagate_write` will send:
        stamped with ``date_updated``, and carrying no order where this collection persists one.
        The propagation completes the row it caches itself (:meth:`_write_ahead_row`).

        :param row: the row the assignment writes
        :ptype row: dict[str, Any]
        :return: nothing
        :rtype: None
        :raises ValueError: when the database would decide any column of it
        """
        sent = {**row, "date_updated": datetime.now(UTC)}
        self._write_ahead_row(without_l2_order(sent) if self.persists_l2_order else sent)

    def _propagate_write(self, entity_id: Any, data: dict[str, Any]) -> None:
        """Non-blocking propagation of a write to L3, L2 and the broadcast (:meth:`_async_propagate_write`)."""
        fire_and_forget(self._async_propagate_write(entity_id, dict(data)))

    async def _async_propagate_write(self, entity_id: Any, data: dict[str, Any]) -> None:
        """carry a subscript write to L3, L2 and the broadcast, under the same contract as :meth:`save_entity`.

        L3 first, unless the collection defers its L3 writes; then L2 as a compare-and-swap at the
        revision read before the L3 write; L1 keeps the row only when L2 took it and no other write
        of the key overlapped this one; then the broadcast. Writing L2 before L3, as this once did,
        let two writers leave L2 holding one row and L3 the other, with nothing left to evict it.

        A write-behind collection writes L1 and L2 first and buffers the L3 write, as
        :meth:`save_entity` does there: its L2 is ahead of L3 by design.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param data: the row, a copy the caller no longer holds
        :ptype data: dict[str, Any]
        :return: nothing
        :rtype: None
        """
        now = datetime.now(UTC)
        data["date_updated"] = now
        if self.persists_l2_order:
            # as in save_entity: a write that won no compare-and-swap stores no order.
            data.update(without_l2_order(data))

        if self._defers_l3_writes:
            assert self._write_buffer is not None
            # refused at the assignment when the database would decide any of it; completed here
            data = self._write_ahead_row(data)
            self._l1_fence.changed(self._fence_key(entity_id))
            if self._l1 is not None:
                self._l1_upsert(data, self.primary_key_columns)
            try:
                await self._save_to_l2(entity_id, data)
            except KvError as exc:
                self._contain_lost_background_write(exc, entity_id)
                return
            # no advance here: the row is not in L3 until the flush, which advances for it.
            await self._announce_row(entity_id, row=data)
            await self._write_buffer.add(self.table_name, entity_id, self._normalise_datetimes_for_write(data))
            return

        with self._l1_fence.watching(self._fence_key(entity_id), writing=True) as ticket:
            before = await self._l2_revision_before_write(entity_id)
            try:
                # a write whose outcome is unknown (it may have landed) is withdrawn from L1 and L2 and announced in
                # one advance before its error reaches the handler below (_write_heard)
                async with self._write_heard([entity_id], [data]):
                    rows_affected = await self.save_to_store(data)
            # BaseException, not Exception: a cancelled write's outcome is as unknown as a failed
            # one's, and CancelledError is not an Exception. Only an Exception is swallowed: this
            # path is fire-and-forget, so there is no caller to hand it to.
            except BaseException as exc:
                log.error(
                    "Background L3 write failed; withdrawing it from L1 and L2",
                    extra={
                        "extra_data": {
                            "entity_id": str(entity_id),
                            "table": self.table_name,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    },
                )
                # L1 took this row synchronously at the assignment; withdraw it from every tier
                # so every reader goes to L3. A write whose outcome is unknown was withdrawn and announced, with an
                # advance, by _write_heard; one the database refused did not land and advances nothing
                if outcome_known(exc):
                    await self._withdraw_from_caches(entity_id)
                if not isinstance(exc, Exception):
                    raise
                return
            if rows_affected == 0:
                # the store kept a different row than the one L1 holds -- a lost race on a fenced
                # table, the DO NOTHING outcome on any other. either way L1 disagrees with L3
                # until withdrawn.
                await self._withdraw_from_caches(entity_id)
                # This path is fire-and-forget: there is no caller left to hand a rowcount back
                # to, and no exception is raised when a CAS fence rejects the write. On an
                # unconditionally fenced collection a 0 here is a LOST WRITE -- the caller's value
                # never reached L3 -- so say so. Left silent for unfenced collections, where 0 is
                # the ordinary "DO NOTHING matched" outcome.
                if self.emits_cas_fence:
                    log.error(
                        "Background L3 write lost its CAS race and was dropped; "
                        "the sync item-assignment write path cannot retry -- use "
                        "save_entity() with a retry loop on a cas_null_safe table",
                        extra={
                            "extra_data": {
                                "entity_id": str(entity_id),
                                "table": self.table_name,
                            }
                        },
                    )
                return
            # the database may have filled in columns the assignment did not name; what is cached
            # is the row L3 holds, never the row as sent.
            # the row is committed. This path has no caller to raise to, so an advance that fails
            # is logged where it failed and the write carries on.
            bump = await self._bump_generation([self.changed_row(entity_id, data)])
            stored = await self._stored_row(entity_id, data)
            if stored is None:
                await self._withdraw_from_caches(entity_id, bump=bump, row=data)
                return
            try:
                await self._cache_committed_row(entity_id, stored, before, ticket)
            except KvError as exc:
                self._contain_lost_background_write(exc, entity_id)
                return

        # Signal other pods to evict stale L1
        await self._announce_row(entity_id, bump=bump, row=stored)

    def _contain_lost_background_write(self, exc: KvError, entity_id: Any) -> None:
        """record a subscript write that L2, this collection's only store, refused.

        :meth:`_save_to_l2` raises this only where :attr:`l2_is_the_store`, and has already dropped
        the row from this pod's L1. The write is fire-and-forget, so there is no caller to raise
        it to: it is recorded here, at ERROR, instead.

        :param exc: the refusal
        :ptype exc: KvError
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        """
        contain(
            exc,
            log=log,
            what="Background write was refused by L2, this collection's only store; the row is lost",
            extra={"entity_id": str(entity_id), "table": self.table_name},
            level="error",
        )

    def __contains__(self, entity_id: Any) -> bool:
        """Check if entity is in L1 cache."""
        return self.exists_in_cache_sync(entity_id)

    # --- Cache coherence signaling ---

    async def aclose(self) -> None:
        """stop whatever background work this collection started. A no-op by default.

        The teardown seam :meth:`CollectionRegistry.close_collections` calls on every registered
        collection. Declared here rather than discovered with ``getattr`` so a subclass's typo or
        changed signature fails as a type error rather than as a logged teardown failure, and so
        an unrelated ``aclose`` on somebody else's object is never called at registry teardown.

        Most collections start nothing and inherit this. A collection that does -- a coordination
        table's periodic flusher -- overrides it and owes its last flush here.

        :return: nothing
        :rtype: None
        """
        return None

    async def _announce_row(
        self,
        entity_id: Any,
        *,
        l2_key_current: bool = False,
        bump: _Bump = _NO_BUMP,
        row: dict[str, Any] | None = None,
    ) -> None:
        """publish one row's message, as every write path of this class does.

        A collection that advanced no generation for the row and declares no
        :attr:`invalidation_columns` is given the call it has always been given, with the
        arguments it has always been given, so a subclass that overrides
        :meth:`_publish_invalidation` to its original signature goes on working untouched.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared column order
        :ptype entity_id: Any
        :param l2_key_current: whether a revision-fenced write left this registry's scoped L2 key
            holding the newest value
        :ptype l2_key_current: bool
        :param bump: the advance of the write generation the row's commit made, when it made one
        :ptype bump: _Bump
        :param row: the row the write saw, for its invalidation columns
        :ptype row: dict[str, Any] | None
        :return: nothing
        :rtype: None
        """
        if bump.token is not None or self.invalidation_columns:
            await self._publish_invalidation(entity_id, l2_key_current=l2_key_current, bump=bump, row=row)
        elif l2_key_current:
            await self._publish_invalidation(entity_id, l2_key_current=True)
        else:
            await self._publish_invalidation(entity_id)

    async def _publish_invalidation(
        self,
        entity_id: Any,
        *,
        l2_key_current: bool = False,
        bump: _Bump = _NO_BUMP,
        row: dict[str, Any] | None = None,
    ) -> None:
        """Signal other pods to evict this entity from their L1 caches.

        ``l2_key_current`` is for revision-fenced writes only: peers sharing this registry's L2
        scope then keep the key rather than evicting it (see
        :attr:`CacheInvalidationMessage.l2_current_scope`).

        ``bump`` is the advance of the table's write generation this row's commit made, when it
        made one: the message names the generation and how many rows the advance covered. ``row``
        is the row the write saw, from which the message takes the declared
        :attr:`invalidation_columns`.

        datasource-task-06 DS-06-04: when ``nats_client`` is missing
        the publish is a no-op -- consumer pods serve stale L1
        entries indefinitely. log a one-shot WARNING the first
        time this happens for a given table so the wiring gap is
        visible in the operator's log. the warning is per-table to
        keep the log scannable across a fleet with many collections.

        design choice: WARNING vs hard-fail-at-construction.
        the spec (DS-06-04) accepted either. WARNING is the
        chosen shape because:

        - the underlying wiring gap (Hub's datasource collections
          constructed without ``nats_client``) is FIXED in
          ``3tears.hub.app.lifespan``; the WARNING is the
          regression net, not the primary fix.
        - several legitimate test scaffolds construct collections
          without a NATS client (SQLite-only L1 tests in
          ``threetears.core``). hard-failing at construction would
          force every such test to stand up a NATS mock for a
          feature it does not exercise.
        - the WARNING fires at the first attempted publish, NOT at
          construction, so collections that never publish (read-
          only utility flows) stay quiet.
        - one-shot dedup means a busy write path doesn't drown
          the log.
        """
        if self._nats_client is None:
            self._warn_missing_nats_client_once()
        await self._registry.publish_invalidation(
            self._nats_client,
            self.table_name,
            entity_id,
            l2_key_current=l2_key_current,
            generation=bump.token,
            bump_rows=bump.rows,
            columns=self._invalidation_values(row),
        )

    def _announce_no_l2_once(self) -> None:
        """log once per table, at INFO, that this collection runs without L2 by design.

        :return: nothing
        :rtype: None
        """
        announced = BaseCollection._no_l2_announced_tables
        if self.table_name in announced:
            return
        BaseCollection._no_l2_announced_tables = announced | {self.table_name}
        log.info(
            "collection runs without L2 by design: table=%s -- L1 + L3 only, no KV copy and no "
            "invalidation broadcast (built with nats_client=NO_L2)",
            self.table_name,
        )

    def _warn_missing_nats_client_once(self) -> None:
        """emit a one-shot WARNING when invalidation cannot publish.

        guards against log spam under workloads that issue many
        writes per second -- the wiring gap is process-wide and
        worth surfacing once. uses a class-level set keyed on
        table_name so collections of distinct types each get one
        warning. a collection built with :data:`NO_L2` has no gap
        to report and is never warned about.

        :return: nothing
        :rtype: None
        """
        if getattr(self, "_no_l2_by_design", False):
            return
        cls = type(self)
        warned: frozenset[str] = getattr(cls, "_missing_nats_warned_tables", None) or frozenset()
        if self.table_name in warned:
            return
        cls._missing_nats_warned_tables = warned | {self.table_name}
        log.warning(
            "collection invalidation is silently disabled: table=%s -- "
            "consumer pods will serve stale L1 entries until the "
            "collection is reconstructed with a non-None nats_client. "
            "wiring gap: datasource-task-06 DS-06-04. a collection with no L2 "
            "by design is built with nats_client=NO_L2 instead.",
            self.table_name,
        )

    # --- Span attribute helpers (no-op when OTel unavailable) ---

    @staticmethod
    def _set_span_attr(key: str, value: Any) -> None:
        """Set an attribute on the current OTel span, if available (a no-op without the tracing extra)."""
        set_span_attribute(key, value)

    def _set_span_table(self) -> None:
        """Set ``cache.table`` on the current span."""
        self._set_span_attr("cache.table", self.table_name)

    # --- Three-tier operations ---

    async def ensure(self, entity_id: Any) -> dict[str, Any] | None:
        """pull entity into L1 cache through L2/L3 if not already present.

        :param entity_id: pk value (single-pk) or tuple of pk values in
            declared column order (composite-pk)
        :ptype entity_id: Any
        :return: entity data dict if found in any tier, ``None`` if not
            found anywhere. after ``ensure()`` returns data, subscript
            access is guaranteed to hit L1 (when L1 is available).
        :rtype: dict[str, Any] | None
        """
        row = self._select_from_l1(entity_id, expiring=True)
        if row is not None:
            record_tier_read(self.table_name, ReadTier.L1)
            return row
        data = await self._pull_through(entity_id)
        return data

    @traced()
    async def get(self, entity_id: Any) -> EntityT | None:
        """three-tier read: L1 -> L2 -> L3, promote on miss.

        :param entity_id: pk value (single-pk) or tuple of pk values in
            declared column order (composite-pk)
        :ptype entity_id: Any
        :return: entity instance on hit in any tier, ``None`` on
            total-miss
        :rtype: EntityT | None
        """
        self._set_span_table()
        data = await self.ensure(entity_id)
        if data is None:
            self._set_span_attr("cache.hit_tier", "miss")
            return None
        self._set_span_attr("cache.hit_tier", "L1+")
        return self._entity_from_read(entity_id, data)

    # ------------------------------------------------------------------
    # L2-first: the write committed in NATS, L3 made to match from L2
    # ------------------------------------------------------------------

    @property
    def reads_l2_first(self) -> bool:
        """whether reads of this collection treat L2 as complete and never fall through to L3.

        :return: ``True`` when :attr:`l2_first` is declared and an L2 client is wired
        :rtype: bool
        """
        return self.l2_first is not None and self._nats_client is not None

    @property
    def writes_l2_first(self) -> bool:
        """whether this collection's writes commit in L2 and are saved to L3 from there.

        :return: ``True`` when :attr:`l2_first` is declared and both L2 and L3 are wired; without L2 the
            collection writes straight to L3
        :rtype: bool
        """
        return self.reads_l2_first and self.l3_pool is not None

    @property
    def waits_for_l3(self) -> bool:
        """whether an L2-first write returns only once L3 has saved it.

        :return: ``True`` when :attr:`l2_first` is declared and waits
        :rtype: bool
        """
        return self.l2_first is not None and self.l2_first.wait_for_l3

    @property
    def l2_first_support(self) -> L2FirstSupport:
        """the L2-first saver's and refiller's access to this collection: bookkeeping, save from L2, refill L2.

        One collaborator the collection owns rather than nine methods on every collection's surface, for
        :mod:`~threetears.core.collections.l2_first` only.

        :return: the collaborator, built once
        :rtype: L2FirstSupport
        """
        support: L2FirstSupport | None = getattr(self, "_l2_first_support_held", None)
        if support is None:
            support = L2FirstSupport(
                table_name=self.table_name,
                scope_of=lambda: self._registry.kv_key_scope,
                ensure_kv=self._ensure_kv,
                l2_key=self.l2_key,
                apply=self._l2_first_apply,
                decode=self._decode_l2_value,
                is_expired=self._row_is_expired,
                save=self.save_to_store,
                delete=self.delete_from_store,
                pages=self._l3_pages,
                id_of_changed=self._id_of_changed,
                id_of_row=self._id_of_row,
                entry_lifetime=self._l2_entry_lifetime,
                encode=lambda row: self.encode_l2_entry(row),
                save_many=getattr(self, "save_many_to_store") if getattr(self, "saves_many_to_store", False) else None,
            )
            self._l2_first_support_held = support
        return support

    def _l3_pages(self, *, page_size: int) -> AsyncIterator[list[dict[str, Any]]]:
        """every row L3 holds for this table, a page at a time, for the refiller.

        The refiller's one whole-table read of L3, made by one claimed worker after L2 is lost, never by
        a pod. A collection over a SQL table reads it in key order (``SchemaBackedCollection``); any other
        L2-first collection overrides this.

        :param page_size: rows per page
        :ptype page_size: int
        :return: the pages, each a list of the refiller's own: it empties a long one off the loop once its rows are put
        :rtype: AsyncIterator[list[dict[str, Any]]]
        :raises NotImplementedError: when this collection cannot read its table in pages
        """
        raise NotImplementedError(
            f"{type(self).__name__} commits L2-first and cannot read its L3 table in pages, so L2 cannot be put "
            f"back from L3: override _l3_pages"
        )

    def _id_of_changed(self, row: ChangedRow) -> Any:
        """the key a changed row names, as this collection addresses rows.

        :param row: the changed row
        :ptype row: ChangedRow
        :return: the single key value, or the tuple of a composite key's
        :rtype: Any
        """
        return row.ids[0] if len(row.ids) == 1 else tuple(row.ids)

    def _id_of_row(self, row: dict[str, Any]) -> Any:
        """the key of a whole row.

        :param row: the row
        :ptype row: dict[str, Any]
        :return: the single key value, or the tuple of a composite key's
        :rtype: Any
        """
        values = tuple(row[column] for column in self.primary_key_columns)
        return values[0] if len(values) == 1 else values

    def _l2_first_epochs(self) -> L2FirstEpochs:
        """the epoch log this collection's L2-first writes commit through.

        :return: the registry's generation source
        :rtype: L2FirstEpochs
        :raises GenerationUnavailableError: when the source cannot commit an L2-first write
        """
        source = self._registry.generation_source
        if not isinstance(source, L2FirstEpochs):
            raise GenerationUnavailableError(
                f"{type(self).__name__} commits L2-first and its registry's generation source "
                f"({type(source).__name__}) cannot advance the epoch log for it: wire "
                f"threetears.epoch.EpochGenerationSource"
            )
        return source

    async def _l2_first_bucket(self) -> KvBucketLike:
        """the L2 bucket an L2-first write commits in.

        :return: the bucket
        :rtype: KvBucketLike
        :raises KvError: when it cannot be opened
        """
        kv = await self._ensure_kv()
        assert kv is not None  # narrow: writes_l2_first means an L2 client is wired
        return kv

    async def _l2_first_read(
        self, kv: KvBucketLike, entity_id: Any, original_timestamp: datetime | None
    ) -> tuple[bytes | None, int]:
        """read the key a write is about to commit, checking the optimistic-lock fence against it.

        :param kv: the bucket
        :ptype kv: KvBucketLike
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param original_timestamp: the ``date_updated`` the writer read, or ``None`` for no fence
        :ptype original_timestamp: datetime | None
        :return: the value the key holds (``None`` for no row) and its latest revision
        :rtype: tuple[bytes | None, int]
        :raises ConcurrentModificationError: when the fence does not match the row L2 holds
        :raises KvError: when L2 cannot be read
        """
        prior, revision = await kv.get_latest(key=self._l2_access_key(entity_id))
        if original_timestamp is not None:
            held = None if prior is None else self._decode_l2_value(prior)
            if not isinstance(held, dict) or held.get("date_updated") != original_timestamp:
                raise ConcurrentModificationError(self.table_name, entity_id, original_timestamp)
        return prior, revision

    async def _l2_first_apply(self, kv: KvBucketLike, entity_id: Any, value: bytes | None, revision: int) -> int | None:
        """apply a committed value (or, with none, a delete) to the key, only while it is at ``revision``.

        :param kv: the bucket
        :ptype kv: KvBucketLike
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param value: the row to put, or ``None`` to delete the key
        :ptype value: bytes | None
        :param revision: the revision the committing writer read
        :ptype revision: int
        :return: the revision the key is at after it; ``None`` when another write moved the key first, or
            L2 refused it (counted; the saver applies the commit from its record)
        :rtype: int | None
        """
        key = self._l2_access_key(entity_id)
        try:
            if value is None:
                if not await kv.delete(key=key, revision=revision):
                    return None
                after, marker = await kv.get_latest(key=key)
                # a write that landed after the delete is someone else's: nothing of this one to fence on
                return marker if after is None else None
            decoded = self._decode_l2_value(value)
            lifetime = self._l2_entry_lifetime(decoded) if isinstance(decoded, dict) else None
            timed = {} if lifetime is None else {"ttl": lifetime}
            return await kv.update(key=key, value=value, revision=revision, **timed)
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="apply",
                what="L2 refused a committed L2-first value; the saver applies it from the epoch's record",
                entity_id=entity_id,
            )
            return None

    async def _settle_l2_first(self, changes: Sequence[EpochChange]) -> None:
        """record that the writer has saved these epochs itself: each one marked settled so the saver does
        not save it again. Their change notes went into L3 with the rows, in the same transaction.

        Runs after L3 has the write, so a failure here does not make the write a failed one: it is logged,
        and the saver, finding no mark, makes L3 match again (harmless).

        :param changes: the epochs the writer committed and saved
        :ptype changes: Sequence[EpochChange]
        :return: nothing
        :rtype: None
        """
        for change in changes:
            parts = split_generation_token(change.token)
            try:
                if parts is not None:
                    await self.l2_first_support.write_state(b"1", "settled", parts[0], str(parts[1]))
            # prawduct:allow prawduct/broad-except -- the write is saved; the saver redoes this harmlessly
            except Exception as exc:
                contain(
                    exc,
                    log=log,
                    what="a saved L2-first epoch was not recorded as settled; the saver saves it again",
                    extra={"table": self.table_name, "epoch": change.token},
                )

    async def _withdraw_committed_l2_first(
        self,
        epochs: L2FirstEpochs,
        kv: KvBucketLike,
        entity_id: Any,
        revision: int,
        prior: bytes | None,
        failure: BaseException,
    ) -> _Bump:
        """take back a committed L2-first write L3 did not save: one more epoch, carrying the prior value.

        The withdrawal is committed as the write was, record first: an epoch naming the key with the value
        it held before (none, for a key that held no row), then applied at the revision the write left.
        Neither epoch is settled: an L3 write that failed may still have landed (a lost connection does not
        say), so the saver makes L3 hold what L2 holds again, harmless where L3 never took the write.

        :param epochs: the epoch log
        :ptype epochs: L2FirstEpochs
        :param kv: the bucket
        :ptype kv: KvBucketLike
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param revision: the revision the write left the key at
        :ptype revision: int
        :param prior: the value the key held before the write; ``None`` for no row
        :ptype prior: bytes | None
        :param failure: why L3 did not save it
        :ptype failure: BaseException
        :return: the withdrawal's advance, to stamp on its broadcast
        :rtype: _Bump
        """
        prior_row = None if prior is None else self._decode_l2_value(prior)
        seen = prior_row if isinstance(prior_row, dict) else None
        changed = self.changed_row(entity_id, seen, l2_key_current=True).model_copy(
            update={"l3_pending": True, "value": prior, "l2_revision": revision}
        )
        bump = _NO_BUMP
        withdrawn = False
        try:
            token = await epochs.advance_continuing(self.table_name, self._record_rows([changed]))
        except GenerationUnavailableError as exc:
            log.error(
                "the withdrawal of an L2-first write did not commit; L2 keeps the value L3 did not take until the "
                "key is next written",
                extra={
                    "extra_data": {
                        "table": self.table_name,
                        "entity_id": str(entity_id),  # convert at border: log extra_data field
                        "error": str(exc),
                    }
                },
            )
        else:
            self._registry.account_generation(self.table_name, token)
            bump = _Bump(token=token, rows=1)
            withdrawn = await self._l2_first_apply(kv, entity_id, prior, revision) is not None
        self._evict_l1(entity_id)
        log.error(
            "an L2-first write was not saved; it is withdrawn from L2 and reported failed",
            extra={
                "extra_data": {
                    "entity_id": str(entity_id),  # convert at border: log extra_data field
                    "table": self.table_name,
                    "error": f"{type(failure).__name__}: {failure}",
                    "l2_withdrawn": withdrawn,
                    "remedy": "retry the write"
                    if withdrawn
                    else "a later write already moved the key on; the saver carries the newest value to L3",
                }
            },
        )
        return bump

    async def _save_l2_first(
        self,
        entity: BaseEntity,
        entity_id: Any,
        data: dict[str, Any],
        original_timestamp: datetime | None,
        working: dict[str, Any],
    ) -> None:
        """commit a save in NATS, then apply it to L2, then (when the collection waits) save it to L3.

        The commit is one epoch record carrying the row and the revision of its key the writer read. Only
        then is the row applied to L2, at that revision; a writer that dies between the two leaves the key
        where it was, and the saver applies the row from the record. See :attr:`l2_first`.

        :param entity: the entity being saved
        :ptype entity: BaseEntity
        :param entity_id: the key its row is kept under
        :ptype entity_id: Any
        :param data: the row, stamped
        :ptype data: dict[str, Any]
        :param original_timestamp: the optimistic-lock fence, or ``None``
        :ptype original_timestamp: datetime | None
        :param working: the entity's data as it stood before the save stamped it
        :ptype working: dict[str, Any]
        :return: nothing
        :rtype: None
        :raises L2LostError: when the change log is absent, so nothing can commit
        :raises ConcurrentModificationError: when the fence does not match L2's row, or another write of the
            key was applied between this one's read and its own apply (this commit then stands as the
            older of the two, and L2 keeps the other)
        :raises Exception: whatever L3 raised for a waiting write, after it was withdrawn
        """
        try:
            epochs = self._l2_first_epochs()
            data = self._write_ahead_row(data)
            kv = await self._l2_first_bucket()
            prior, revision = await self._l2_first_read(kv, entity_id, original_timestamp)
            payload = self.encode_l2_entry(data)
            changed = self.changed_row(entity_id, data, l2_key_current=True).model_copy(
                update={"l3_pending": True, "value": payload, "l2_revision": revision}
            )
            with self._l1_fence.watching(self._fence_key(entity_id), writing=True) as ticket:
                token = await epochs.advance_continuing(self.table_name, self._record_rows([changed]))
                self._registry.account_generation(self.table_name, token)
                won = await self._l2_first_apply(kv, entity_id, payload, revision)
                if won is not None and self._l1 is not None and self._l1_fence.still_newest(ticket):
                    self._l1_upsert(data, self.primary_key_columns)
                else:
                    self._evict_l1(entity_id)
        except KvError as exc:
            self._withdraw_unstored(entity, entity_id, working)
            degrade_l2(exc, table=self.table_name, op="put", what="L2-first save refused", l2_is_the_store=True)
            raise
        except BaseException:
            self._withdraw_unstored(entity, entity_id, working)
            raise
        bump = _Bump(token=token, rows=1)
        if won is None:
            _, latest = await kv.get_latest(key=self._l2_access_key(entity_id))
            if latest != revision:
                # another write of the key was applied first: L2 keeps it, and the saver carries it
                await self._announce_row(entity_id, l2_key_current=True, bump=bump, row=data)
                self._withdraw_unstored(entity, entity_id, working)
                raise ConcurrentModificationError(self.table_name, entity_id, original_timestamp or datetime.min)
        committed = EpochChange(table=self.table_name, token=token, rows=[changed])
        if self.waits_for_l3:
            try:
                if await self.save_to_store(data, None) == 0:
                    if entity.is_new:
                        raise RuntimeError(f"L3 saved no row for {self.table_name} entity {entity_id}")
                    raise ConcurrentModificationError(self.table_name, entity_id, original_timestamp or datetime.min)
            except BaseException as exc:
                withdrawal = await self._withdraw_committed_l2_first(
                    epochs, kv, entity_id, won if won is not None else revision, prior, exc
                )
                self._withdraw_unstored(entity, entity_id, working)
                await self._announce_row(entity_id, l2_key_current=True, bump=withdrawal, row=data)
                raise
            await self._settle_l2_first([committed])
        entity.mark_clean()
        entity.original_date_updated = data.get("date_updated")
        entity.hold_row(data)
        await self._announce_row(entity_id, l2_key_current=True, bump=bump, row=data)

    async def _delete_l2_first(self, entity_id: Any) -> bool:
        """commit a delete in NATS, then apply it to L2, then (when the collection waits) to L3.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: always ``True``
        :rtype: bool
        :raises L2LostError: when the change log is absent, so nothing can commit
        :raises Exception: whatever L3 raised for a waiting delete, after it was withdrawn
        """
        epochs = self._l2_first_epochs()
        try:
            kv = await self._l2_first_bucket()
            prior, revision = await self._l2_first_read(kv, entity_id, None)
        except KvError as exc:
            degrade_l2(exc, table=self.table_name, op="delete", what="L2-first delete refused", l2_is_the_store=True)
            raise
        self._evict_l1(entity_id)
        if prior is None:
            # L2 is complete and holds no row: there is nothing to delete, here or in L3
            return True
        prior_row = self._decode_l2_value(prior)
        seen = prior_row if isinstance(prior_row, dict) else None
        changed = self.changed_row(entity_id, seen, l2_key_current=True).model_copy(
            update={"l3_pending": True, "value": None, "l2_revision": revision}
        )
        with self._l1_fence.watching(self._fence_key(entity_id), writing=True):
            token = await epochs.advance_continuing(self.table_name, self._record_rows([changed]))
            self._registry.account_generation(self.table_name, token)
            won = await self._l2_first_apply(kv, entity_id, None, revision)
        self._evict_l1(entity_id)
        committed = EpochChange(table=self.table_name, token=token, rows=[changed])
        bump = _Bump(token=token, rows=1)
        if self.waits_for_l3:
            cascaded = await self.delete_cascaded([entity_id])
            try:
                await self.delete_from_store(entity_id)
            except BaseException as exc:
                withdrawal = await self._withdraw_committed_l2_first(
                    epochs, kv, entity_id, won if won is not None else revision, prior, exc
                )
                await self._announce_row(entity_id, l2_key_current=True, bump=withdrawal, row=seen)
                raise
            await self._settle_l2_first([committed])
            await self._announce_row(entity_id, l2_key_current=True, bump=bump, row=seen)
            await announce_delete_cascade(self, cascaded)
            return True
        await self._announce_row(entity_id, l2_key_current=True, bump=bump, row=seen)
        return True

    async def _l2_first_miss(self, entity_id: Any, lookup: _L2Lookup) -> None:
        """answer an L2 miss of an L2-first collection: an absence while L2 is complete, never an L3 read.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param lookup: what the L2 read found
        :ptype lookup: _L2Lookup
        :return: nothing; the key is absent
        :rtype: None
        :raises L2LostError: when L2 could not be read, or does not hold the table complete
        """
        if lookup.revision is None:
            raise L2LostError(f"{self.table_name}: L2 could not be read for {entity_id!s}, and L3 is not read")
        if not await self.l2_first_support.complete():
            raise L2LostError(
                f"{self.table_name}: L2 does not hold the table complete (lost, or not yet refilled); "
                f"{entity_id!s} is not held here"
            )
        record_tier_read(self.table_name, ReadTier.L2)

    @traced()
    async def save_entity(
        self,
        entity: BaseEntity,
        *,
        conn: Any = None,
    ) -> None:
        """save entity through the three-tier write path.

        **Cached only while still the newest write.** On a collection with an L3 pool
        and an L2 bucket, the key's latest L2 revision is read before the L3 write, and the
        committed row is written to L2 as a compare-and-swap at that revision rather than as an
        unconditional put. L3 is a round trip, and a later save of the same row -- this
        replica's own, or a peer's -- can complete inside it; when it has, the swap is refused,
        the key is deleted from L2 and from this replica's L1, and the next read takes whichever
        row L3 committed last. L1 caches the row only when L2 took it. The ordering needs no
        order columns: the L2 revision read before the write is the fence, on every collection.
        The save itself never fails for it; an unreadable L2 caches nothing and the save still
        succeeds.

        **The handle holds what it saved.** Whether or not any tier took the row, the saved entity
        holds the row as stored (:meth:`BaseEntity.hold_row`) and answers from it, never from L1's
        copy of the key: that copy is a cache a caller's transaction settling the key, a peer's
        broadcast or expiry may drop at any time, and a later write may replace.

        **Cached only while no other write of the key overlapped it, in this process.** L1 takes
        the row only when no other save of the same key was in flight while this one was, and no
        eviction of the key landed meanwhile. Overlapping saves can reach L3 in an order neither
        sees; both drop the key from L1 and the next read takes whichever row L3 kept. On a
        collection with an L3 pool and no L2 this is the only ordering there is.

        **Joining a caller's transaction caches nothing until it ends.** With ``conn``, the row is
        written to L3 inside the caller's transaction and is not final when this returns, so no
        tier takes it and nothing is broadcast: the entity's working copy leaves L1 for its own
        change buffer. The connection's transaction must have been opened by
        :class:`~threetears.core.collections.caller_transaction.CallerTransaction`, which evicts the
        key from L1 and L2 and broadcasts the eviction once the transaction has committed or
        rolled back; the next read takes whichever row L3 ended with.

        **Cached as L3 holds it.** A row that leaves columns for the database to decide -- a
        server default for a column it does not name, the stored value an update keeps
        (:meth:`columns_decided_by_store`) -- is read back from L3 once the write commits, and the
        read is what L2, L1 and the handle keep. A read back that fails caches nothing; the save
        still succeeds and the next read goes to L3. A write-behind collection, whose L2 takes the
        row before L3 does, refuses such a row with ``ValueError`` before any tier takes it.

        Unchanged elsewhere: a collection with no L3 pool (L2 is its source of truth) and a
        write-behind collection keep the unconditional put, and a collection with no L2 caches in
        L1 as before, subject to the in-process ordering above.

        :param entity: entity instance to persist
        :ptype entity: BaseEntity
        :param conn: optional **backend-specific connection** (e.g. an asyncpg
            connection for the SQL backend) whose transaction the L3 write
            joins, in place of :attr:`l3_pool`, so it commits or rolls back
            with whatever else the caller issued on it. the transaction must
            be open through ``CallerTransaction(conn)``. ``None`` lets the
            collection's own L3 store service the write. refused on a
            collection that caches absences, whose write generation must
            advance after the commit, and on one that defers its L3 writes,
            whose row would reach L3 outside the transaction
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises ConcurrentModificationError: on optimistic-lock fence
            mismatch when the entity carries an
            ``original_date_updated`` value
        :raises ValueError: when ``conn`` is passed to a collection that caches absences or defers
            its L3 writes, or its transaction was not opened by ``CallerTransaction``; and when a
            collection that defers its L3 writes is given a row the database would complete
        :raises GenerationUnavailableError: when a collection that caches absences, or one switched
            on to carry a write generation (:attr:`write_generation`), committed the write but
            could not advance its write generation; retry the save
        :raises KvError: when L2 is this collection's store (:attr:`l2_is_the_store`) and refused
            the row; no tier keeps it and the entity keeps its unsaved edits
        """
        self._set_span_table()
        data = entity.to_dict()
        # The key is derived from the PAYLOAD, not from the entity's
        # construction-time ``addressing_id``. Those agree whenever
        # ``to_dict()`` reads the L1 row (that row is fetched BY the
        # construction-time key), but diverge when ``to_dict()`` falls
        # back to ``_changes`` -- no L1 backend wired, or the L1 row
        # evicted -- and a pk column has since been written. Keying L2
        # by the stale value while L3 takes the payload caches one
        # partition's row under another's key, which is the exact
        # cross-partition bleed the composite key exists to prevent.
        # ``strict`` makes a payload missing a pk column raise here
        # rather than silently addressing the scalar.
        entity_id: Any = derive_addressing_id(entity.id, data, self, strict=True)
        original_timestamp = getattr(entity, "original_date_updated", None)
        # the entity's working copy as it stood before this save stamped it: what the handle
        # keeps if the L3 write does not land (see ``_withdraw_unstored``).
        working = dict(data)
        if self.persists_l2_order:
            # only a won compare-and-swap stores an order. A save that won none must not carry
            # one it copied from the row it read: at its own L3 write it would pose as that swap,
            # and a buffered flush of it would be refused as the row it already is.
            data = without_l2_order(data)

        now = datetime.now(UTC)
        if entity.is_new:
            data["date_created"] = now
        if "date_updated" in data or not entity.is_new:
            data["date_updated"] = now

        # Datetime values flow through aware-UTC end to end. Per-column
        # coercion at the L3 backend border is the responsibility of
        # subclasses (SchemaBackedCollection drives this from declared
        # column types). collections-task-05 eliminated DATETIME_TYPE /
        # TIMESTAMP from the platform; the unconditional tzinfo strip
        # that used to live here was load-bearing only while TIMESTAMP
        # columns existed and is gone with them.

        if self.writes_l2_first:
            if conn is not None:
                raise ValueError(
                    f"{type(self).__name__} commits L2-first, so a save cannot join a caller's transaction: the "
                    f"write commits in NATS, before and outside it"
                )
            await self._save_l2_first(entity, entity_id, data, original_timestamp, working)
            return
        defer = self._defers_l3_writes
        if conn is not None and self._negative_cache_writes_advance:
            # the write joins a transaction the caller commits later; the generation would advance
            # before the row is visible, and a reader in between would record it absent under the
            # new generation, where no later advance reaches it.
            raise ValueError(
                f"{type(self).__name__} caches absences and cannot join a caller's transaction: its "
                f"write generation must advance after the commit, which only the collection's own "
                f"write can guarantee"
            )
        if conn is not None and defer:
            raise ValueError(
                f"{type(self).__name__} defers its L3 writes to a write buffer, so a save cannot join a "
                f"caller's transaction: the row would reach L3 at the next flush, outside it"
            )
        caller_transaction: CallerTransaction | None = None
        if conn is not None:
            caller_transaction = CallerTransaction.join(conn, writer=f"{type(self).__name__}.save_entity")
        bump = _NO_BUMP
        # the row this save's message takes its invalidation columns from: as stored, where read back
        announced: dict[str, Any] = data
        # the row as each tenant it just left held it, when the write moved it (tenant_moves): named beside it
        left: list[dict[str, Any]] = []

        if defer:
            # the row is visible in L1 and L2 before L3 by design: L2 is ahead of L3 for up to one
            # flush interval, so it must already be the row L3 will hold. A read of the key in
            # flight read it before this write.
            try:
                data = self._write_ahead_row(data)
            except ValueError:
                self._withdraw_unstored(entity, entity_id, working)
                raise
            self._l1_fence.changed(self._fence_key(entity_id))
            if self._l1 is not None:
                self._l1_upsert(data, self.primary_key_columns)
            try:
                await self._save_to_l2(entity_id, data)
            except KvError:
                # raised only where L2 is the store (l2_is_the_store): no tier took the row
                self._withdraw_unstored(entity, entity_id, working)
                raise
            assert self._write_buffer is not None
            await self._write_buffer.add(self.table_name, entity_id, self._normalise_datetimes_for_write(data))
            entity.mark_clean()
            entity.original_date_updated = data.get("date_updated")
            # a saved handle answers from the row it saved, never from L1's copy of the key, which
            # any eviction may drop and any later write may replace.
            entity.hold_row(data)
            # no advance here: the row is not in L3 until the flush, which advances for it.
            announced = data
        elif caller_transaction is not None:
            # enrolled before the write, so a write whose outcome is unknown -- it raised, but the
            # caller may still commit what reached L3 -- is settled with the rest.
            caller_transaction.enroll(self, entity_id, row=data)
            held = await self._store_uncommitted(entity, entity_id, data, original_timestamp, working, conn)
            # the eviction's broadcast takes its invalidation columns from the row as stored
            caller_transaction.restate(self, entity_id, row=held)
            for each in self._rows_left(held):
                # a key written twice is evicted twice (CallerTransaction.enroll): once for each tenant
                caller_transaction.enroll(self, entity_id, row=each)
            # nothing is cached and nothing is broadcast until the caller's transaction ends
            # (CallerTransaction settles every key its writes touched).
            return
        else:
            with self._l1_fence.watching(self._fence_key(entity_id), writing=True) as ticket:
                # L2's state BEFORE the L3 write: the row reaches L2 below only if nothing has
                # touched the key since (see _cache_committed_row).
                before = await self._l2_revision_before_write(entity_id)
                try:
                    async with self._write_heard([entity_id], [data]):
                        rows_affected = await self.save_to_store(data, original_timestamp)
                # BaseException, not Exception: a cancellation mid-write leaves the outcome as
                # unknown as any failure does, and CancelledError is not an Exception.
                except BaseException:
                    self._withdraw_unstored(entity, entity_id, working)
                    raise
                if rows_affected == 0:
                    self._withdraw_unstored(entity, entity_id, working)
                    if entity.is_new:
                        raise RuntimeError(
                            f"L3 insert failed for {self.table_name} entity {entity_id}: 0 rows affected"
                        )
                    raise ConcurrentModificationError(self.table_name, entity_id, original_timestamp or datetime.min)
                # the row is committed: advance the generation before anything else, so an absence
                # a reader recorded from an L3 read that predated this commit stops answering as
                # soon as possible. a failure is raised only once L1, L2 and the broadcast have run.
                left = self._rows_left(data)
                bump = await self._bump_after_commit(
                    [self.changed_row(entity_id, data), *(self.changed_row(entity_id, each) for each in left)]
                )
                # the database may have filled in columns the row did not name; what every tier
                # and the handle keep is the row L3 holds, never the row as sent.
                stored = await self._stored_row(entity_id, data)
                announced = data if stored is None else stored
                if stored is None:
                    entity.mark_clean()
                    # committed, but not readable back: nothing caches it, and the handle keeps
                    # what it sent until it is reloaded.
                    entity.original_date_updated = data.get("date_updated")
                    await self._drop_unread_row(entity_id)
                    entity.hold_row(data)
                else:
                    try:
                        await self._cache_committed_row(entity_id, stored, before, ticket)
                    except KvError:
                        # raised only where L2 is the store (l2_is_the_store): the row
                        # was written nowhere another replica reads, so the handle keeps its
                        # unsaved edits, as for an L3 write that did not land.
                        self._withdraw_unstored(entity, entity_id, working)
                        raise
                    entity.mark_clean()
                    entity.original_date_updated = stored.get("date_updated")
                    # a key the stored row does not carry is one this table does not hold: the
                    # caller's own, which a read back cannot speak to. the handle keeps it; the
                    # tiers do not, since they hold what an L3 read gives.
                    carried = {key: value for key, value in data.items() if key not in stored}
                    # the handle holds the row as stored whether or not L1 took it: L1's copy of
                    # the key is a cache any eviction may drop (a caller's transaction settling
                    # the key, a peer's broadcast, expiry) and any later write may replace, and
                    # a handle reading through it would answer None, or another version.
                    entity.hold_row({**carried, **stored})

        if left:
            # one message a row the advance covers: the key for its new tenant, and for each tenant it left
            await self._publish_rows(
                [entity_id] * (1 + len(left)), [announced, *left], generation=bump.token, bump_rows=bump.rows
            )
        else:
            await self._announce_row(entity_id, bump=bump, row=announced)
        if bump.failure is not None:
            raise bump.failure

    def _rows_left(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        """the row as each tenant the write just made of it left held it: one copy a moveable column the write moved
        (``TableSchema.moveable``), that column holding the value it left. The store noted the moves from the
        statement's own ``RETURNING`` (:func:`~threetears.core.ddl.tenant_moves.note_moves`); taken here, so the next
        write starts afresh. The write's record and messages name each copy beside the row, so the old tenant's
        followers evict the key (:mod:`~threetears.core.ddl.tenant_moves`). Empty when the write moved nothing.

        :param row: the row as the write sent (or stored) it
        :ptype row: dict[str, Any]
        :return: the copies, function-local
        :rtype: list[dict[str, Any]]
        """
        return [{**row, column: former} for column, former in taken_moves(self.table_name)]

    async def _store_uncommitted(
        self,
        entity: BaseEntity,
        entity_id: Any,
        data: dict[str, Any],
        original_timestamp: datetime | None,
        working: dict[str, Any],
        conn: Any,
    ) -> dict[str, Any]:
        """write a row to L3 inside a caller's transaction, leaving no tier holding it.

        The row is not final until the caller's transaction ends, so no cache may take it: the
        entity's working copy leaves L1 for the entity's own change buffer, and nothing reaches L2
        or the broadcast. The :class:`CallerTransaction` evicts the key from every tier once the
        transaction has ended.

        The handle holds the row as stored. A row that leaves columns for the database to decide
        (:meth:`columns_decided_by_store`) is read back over ``conn``
        (:meth:`fetch_from_store_in_transaction`), which sees this uncommitted write, and the
        handle holds that read, with any key of the row as sent that the table does not hold. A
        read back that raises is raised, as a failed write is, and the handle keeps its unsaved
        edits: a failed statement leaves the caller's transaction unusable, so the caller must
        learn of it. A read that answers ``None`` leaves the handle holding the row as sent.

        :param entity: the entity being saved
        :ptype entity: BaseEntity
        :param entity_id: the key its row is cached under
        :ptype entity_id: Any
        :param data: the row, stamped
        :ptype data: dict[str, Any]
        :param original_timestamp: the optimistic-lock fence, or ``None`` for an insert
        :ptype original_timestamp: datetime | None
        :param working: the entity's data as it stood before the save stamped it
        :ptype working: dict[str, Any]
        :param conn: the caller's connection, with its transaction open
        :ptype conn: Any
        :return: the row the handle holds: as stored, or as sent when it was not read back
        :rtype: dict[str, Any]
        :raises ConcurrentModificationError: on an optimistic-lock fence mismatch
        :raises RuntimeError: when an insert affects no row
        """
        try:
            with self._naming_changed([self.changed_row(entity_id, data)]):
                rows_affected = await self.save_to_store(data, original_timestamp, conn=conn)
        # BaseException, not Exception: CancelledError is not an Exception, and a cancelled write
        # leaves the outcome as unknown as any failure does.
        except BaseException:
            self._withdraw_unstored(entity, entity_id, working)
            raise
        if rows_affected == 0:
            self._withdraw_unstored(entity, entity_id, working)
            if entity.is_new:
                raise RuntimeError(f"L3 insert failed for {self.table_name} entity {entity_id}: 0 rows affected")
            raise ConcurrentModificationError(self.table_name, entity_id, original_timestamp or datetime.min)
        # never completed (complete_written_row): an update keeps the stored value of a column the
        # row leaves out, so only a read on the caller's connection knows that value.
        held = data
        if self.l3_pool is not None and self.columns_decided_by_store(data):
            try:
                stored = await self.fetch_from_store_in_transaction(entity_id, conn=conn)
            # BaseException, not Exception: a cancelled read leaves the handle as unsettled as a
            # failed one, and CancelledError is not an Exception.
            except BaseException:
                self._withdraw_unstored(entity, entity_id, working)
                raise
            if stored is not None:
                # a key the stored row does not carry is the caller's own; the handle keeps it
                carried = {key: value for key, value in data.items() if key not in stored}
                held = {**carried, **stored}
        entity.mark_clean()
        entity.original_date_updated = held.get("date_updated")
        self._evict_l1(entity_id)
        entity.hold_row(held)
        return held

    def _withdraw_unstored(self, entity: BaseEntity, entity_id: Any, working: dict[str, Any]) -> None:
        """take an entity's working copy out of L1 after its write did not land.

        the write is L3's, or L2's on a collection whose L2 is the store (:attr:`l2_is_the_store`).

        an entity is a proxy onto its L1 row: construction writes the row and every attribute
        set writes through, so by the time :meth:`save_entity` reaches L3 the working copy is
        already this pod's cached answer for that key. when the write is refused (a lost CAS
        race, an insert that found the row taken) or fails, that copy is state L3 never took.
        left in L1 it is served as stored: a writer that lost retries through :meth:`ensure`,
        finds its own change "present", and stops without it ever reaching L3.

        the row is evicted rather than repaired: this pod cannot know the stored row without
        reading it, and a miss is exactly that read, taken by the next reader. nothing else is
        touched. L2 and the peers' L1 never held the working copy -- only a write that landed
        publishes to L2 or broadcasts -- and the winner's own write already invalidated them.

        the working copy moves into the entity's own change buffer, so the caller's handle
        still reads what it was trying to save, and a retry through the same handle writes it.

        :param entity: the entity whose save did not land
        :ptype entity: BaseEntity
        :param entity_id: the key its row is cached under
        :ptype entity_id: Any
        :param working: its data as it stood before the save stamped it
        :ptype working: dict[str, Any]
        :return: nothing
        :rtype: None
        """
        self._evict_l1(entity_id)
        entity.hold_row(working)
        log.info(
            "a save did not land; its working copy was withdrawn from L1",
            extra={"extra_data": {"table": self.table_name, "entity_id": str(entity_id)}},
        )

    async def _l2_revision_before_write(self, entity_id: Any) -> _L2BeforeWrite:
        """read the revision of the key's latest L2 message before a save writes L3.

        The fence :meth:`_cache_committed_row` writes L2 at. Only a collection with an L3 pool and
        an L2 bucket is fenced: without L3, L2 is the source of truth and a save's put is
        last-writer-wins by contract; without L2 there is nothing to write.

        A failed read leaves the save fenced with no revision, so the committed row is never
        cached: the save itself still succeeds, since L3 is the durable record and a miss is
        always correct. It degrades to a warning as every L2 access on a three-tier path does.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: whether the save's L2 write is fenced, and the revision to fence it at
        :rtype: _L2BeforeWrite
        """
        before = _L2BeforeWrite(fenced=False, revision=None)
        if self.l3_pool is not None:
            try:
                kv = await self._kv_to_read()
                if kv is not None:
                    _, revision = await kv.get_latest(key=self._l2_access_key(entity_id))
                    before = _L2BeforeWrite(fenced=True, revision=revision)
            except KvError as exc:
                before = _L2BeforeWrite(fenced=True, revision=None)
                degrade_l2(
                    exc,
                    table=self.table_name,
                    op="get",
                    what="L2 read before a save failed; the saved row is not cached and the next read goes to L3",
                    l2_is_the_store=self.l2_is_the_store,
                    entity_id=entity_id,
                )
        return before

    async def _cache_committed_row(
        self, entity_id: Any, data: dict[str, Any], before: _L2BeforeWrite, ticket: KeyTicket
    ) -> None:
        """cache a row whose L3 write committed, in L2 and L1, only while no later write has touched the key.

        The L3 write is a round trip, and a later save of the same row can complete inside it:
        this replica's own, or a peer's, whose broadcast has already evicted this replica's L1 and
        deleted the shared key. An unconditional put of this row after that would leave it in L2,
        and in L1, behind L3 with nothing left to evict it.

        So on a fenced collection the row is written to L2 at ``before.revision`` -- the key's
        latest message as read before the L3 write -- and lands only while the key's history is
        exactly as that read found it. A write that lands was the newest when it landed: any save
        that committed after this one read the key after this one did, so it either finds this
        write and replaces it, or finds the key changed and evicts it. A refused write does not
        know whether the key now holds a newer row or an older one, so it deletes the key and
        every reader goes to L3, which holds whichever write committed last.

        L1 takes the row only when L2 took it (or there is no fenced L2), and only while this
        process's own fence still names this write the newest (:class:`L1Fence`): no other write
        of the key overlapped it and no eviction landed since it began. That second check is the
        whole fence for a collection with an L3 pool and no L2, whose overlapping saves reach L3
        in an order neither can see. The check and the L1 write run with no await between them;
        otherwise the key is dropped from L1.

        A collection with no L3 pool is left as it was: its L1 or L2 is the source of truth, so
        there is nothing to drop the row back to, and its writes are last-writer-wins -- L1 takes
        the row, then L2 takes it with an unconditional put.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param data: the row as committed
        :ptype data: dict[str, Any]
        :param before: L2's state for the key as read before the L3 write
        :ptype before: _L2BeforeWrite
        :param ticket: the write's ticket on the key, taken before its first await
        :ptype ticket: KeyTicket
        :return: nothing
        :rtype: None
        """
        self._clear_l1_marker(entity_id)
        landed = True
        if before.fenced:
            landed = await self._write_l2_at(entity_id, data, before.revision)
        newest = self.l3_pool is None or self._l1_fence.still_newest(ticket)
        cached = self._l1 is not None and landed and newest
        if cached:
            assert self._l1 is not None  # narrow: cached implies an L1 backend
            self._l1_upsert(data, self.primary_key_columns)
        else:
            self._evict_l1(entity_id)
        if not before.fenced:
            await self._save_to_l2(entity_id, data)

    async def _write_l2_at(self, entity_id: Any, data: dict[str, Any], revision: int | None) -> bool:
        """write a committed row to L2 at ``revision``, or delete the key when that is refused.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param data: the row as committed
        :ptype data: dict[str, Any]
        :param revision: the key's latest revision as read before the L3 write, ``0`` when it had
            no message; ``None`` when that read failed, which writes nothing and deletes the key
        :ptype revision: int | None
        :return: whether L2 now holds this row
        :rtype: bool
        """
        written = False
        try:
            kv = await self._ensure_kv()
            if kv is not None and revision is not None:
                payload = self.encode_l2_entry(data)
                lifetime = self._l2_entry_lifetime(data)
                timed = {} if lifetime is None else {"ttl": lifetime}
                written = (
                    await kv.update(key=self._l2_access_key(entity_id), value=payload, revision=revision, **timed)
                    is not None
                )
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="put",
                what="L2 write after a save failed; the key is dropped and the next read goes to L3",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
        if not written:
            # the key may hold a row older than the one L3 now has; a delete is always correct,
            # since the next read seeds L2 from L3 at the deletion's revision.
            await self._delete_from_l2(entity_id)
            log.debug(
                "a saved row did not reach L2 at the revision read before its L3 write; the key is dropped",
                extra={"extra_data": {"entity_id": str(entity_id), "table": self.table_name}},
            )
        return written

    async def persist_to_store(self, data: dict[str, Any], *, conn: Any = None) -> int:
        """Persist a write-buffer entry to L3. Used by ``flush_pending``.

        A buffered compare-and-swap row -- one carrying the order its swap won, on a collection
        that persists it -- is written through :meth:`save_ordered_to_store`, so a flush that
        arrives after a newer winner's leaves the newer row in place.

        :param data: row payload keyed by column name
        :ptype data: dict[str, Any]
        :param conn: optional **backend-specific transaction handle** that overrides
            :attr:`l3_pool` for this write, so the flush can persist a toposorted batch
            inside ONE backend transaction (``flush_pending`` atomic-batch path).
            ``None`` uses the collection's own L3 store (the per-entity fallback).
        :ptype conn: Any
        :return: rows affected reported by the backend; for an ordered row, 0 when a row with a
            newer-or-equal order is already stored
        :rtype: int
        """
        rows: int
        key = tuple(data[column] for column in self.primary_key_columns)
        # a flushed row is announced as leaving this scope's L2 key current, and named so
        with self._naming_changed([self.changed_row(key if len(key) > 1 else key[0], data, l2_key_current=True)]):
            if self.persists_l2_order and l2_order_of(data) is not None:
                rows = await self.save_ordered_to_store(data, conn=conn)
                if rows == 0:
                    rows = await self._persist_over_an_earlier_life(key if len(key) > 1 else key[0], data, conn=conn)
            else:
                rows = await self.save_to_store(data, conn=conn)
        return rows

    @traced()
    async def reload_entity(self, entity: BaseEntity) -> None:
        """Reload entity from L3; from L2 for an L2-first collection (:attr:`l2_first`), whose record L2 is."""
        self._set_span_table()
        # addressing_id, not id: on a composite-pk table the bare row id
        # addresses nothing, and every tier below this line keys off the
        # full tuple.
        entity_id = entity.addressing_id
        if self.reads_l2_first:
            await self._reload_l2_first(entity, entity_id)
            return
        if self._write_buffer is not None:
            await self._write_buffer.remove(self.table_name, entity_id)
        with self._l1_fence.watching(self._fence_key(entity_id), writing=False) as ticket:
            # L2's state BEFORE the L3 read, so the refresh below lands only if nothing was written
            # to the key in between (see _seed_l2).
            before = await self._l2_latest_before_refresh(entity_id)
            data = await self.fetch_from_store(entity_id)
            if data is None:
                raise ValueError(f"Entity {entity_id} not found in storage")
            # the handle holds the row it reloaded, as a loaded handle holds the row it read: L1's
            # copy is the fenced write below, never set_data's, and the handle never answers from it.
            entity.hold_row(data)
            entity.set_data(data)
            entity.original_date_updated = data.get("date_updated")
            if self._l1 is not None:
                if self._l1_fence.still_newest(ticket):
                    # Stamped: this row came from L3, so its provenance is a lower tier
                    # even though no pull-through ran. Leaving it unstamped would make a
                    # freshly-reloaded row read as locally authored, and locally
                    # authored rows never expire.
                    self._l1_upsert(data, self.primary_key_columns)
                else:
                    # a write or eviction of the key overlapped the read, so the row may already be
                    # older than L3's: the handle keeps it, L1 does not.
                    self._evict_l1(entity_id)
        if before is not None:
            live, revision = before
            # a live L2 value is refreshed only where L3 is never behind L2: a collection whose L3
            # writes are deferred, or whose rows l2_cas_mutate orders, can hold a newer value in L2
            # than in L3 (a persist not yet landed), and replacing it would move every reader back.
            if not live or not (self._defers_l3_writes or self.persists_l2_order):
                await self._seed_l2(entity_id, data, revision)
        await self._announce_row(entity_id)

    async def _reload_l2_first(self, entity: BaseEntity, entity_id: Any) -> None:
        """reload an L2-first entity from L2, never L3.

        :param entity: the entity to reload
        :ptype entity: BaseEntity
        :param entity_id: its key
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        :raises ValueError: when L2 holds the table complete and no row for the key
        :raises L2LostError: when L2 could not be read or does not hold the table complete
        """
        with self._l1_fence.watching(self._fence_key(entity_id), writing=False) as ticket:
            lookup = await self._l2_lookup(entity_id)
            data = lookup.row
            if data is None:
                await self._l2_first_miss(entity_id, lookup)
                raise ValueError(f"Entity {entity_id} not found in storage")
            entity.hold_row(data)
            entity.set_data(data)
            entity.original_date_updated = data.get("date_updated")
            if self._l1 is not None:
                if self._l1_fence.still_newest(ticket):
                    self._l1_upsert(data, self.primary_key_columns)
                else:
                    self._evict_l1(entity_id)

    async def _l2_latest_before_refresh(self, entity_id: Any) -> tuple[bool, int] | None:
        """read whether L2 holds a live value for ``entity_id``, and its latest revision.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :return: ``(holds a live value, latest revision)``, or ``None`` when there is no L2 or it
            could not be read -- in which case a refresh leaves L2 alone
        :rtype: tuple[bool, int] | None
        """
        result: tuple[bool, int] | None = None
        try:
            kv = await self._kv_to_read()
            if kv is not None:
                raw, revision = await kv.get_latest(key=self._l2_access_key(entity_id))
                # an entry of another shape (l2_shape) is no live value: the refresh replaces it
                result = (raw is not None and raw.startswith(self._l2_shape_header), revision)
        except KvError as exc:
            degrade_l2(
                exc,
                table=self.table_name,
                op="get",
                what="L2 read before a reload failed; the reload leaves L2 as it is",
                l2_is_the_store=self.l2_is_the_store,
                entity_id=entity_id,
            )
        return result

    @traced()
    async def delete(self, entity_id: Any, *, conn: Any = None) -> bool:
        """delete entity from all tiers.

        **On a caller's transaction** (``conn``, its transaction opened by
        :class:`~threetears.core.collections.caller_transaction.CallerTransaction`): the same steps, written on
        ``conn``, so the delete commits or rolls back with the rest of the caller's work. A declared ``RESTRICT`` /
        ``NO ACTION`` child is refused before anything is written; a stamped row's declared foreign-key actions are
        taken, children before the parent, on ``conn``; and the row and every row those actions reach are announced
        once the transaction's COMMIT has landed, or was sent and never answered (the unknown-outcome rule), never
        after a rollback (:meth:`CallerTransaction.after_commit`). A failure to advance a write generation then is the
        transaction's error, as for every write joined to it. The row leaves this process's L1 at once. A collection
        whose direct delete does what a caller's transaction cannot keep -- it caches absences, commits L2-first or
        defers its L3 writes, or deletes its own way (it overrides ``delete_from_store`` below the class whose
        :meth:`delete_from_store_on` it inherits) -- refuses ``conn`` before anything is read or written.

        :param entity_id: pk value (single-pk) or tuple of pk values in
            declared column order (composite-pk)
        :ptype entity_id: Any
        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``; None for a delete
            of its own
        :ptype conn: Any
        :return: always ``True`` (delete is idempotent across tiers)
        :rtype: bool
        :raises ValueError: with ``conn``, when its transaction was not opened by ``CallerTransaction``, or the
            collection commits L2-first, defers its L3 writes, caches absences, deletes its own way (an overridden
            ``delete_from_store``) or cannot delete on a caller's connection
        :raises DeltaFileRefusedError: with ``conn``, on a schema-backed table that opts in to delta files (a delete
            of one key records no file): delete it with ``delete_rows``
        :raises KvError: when L2 is this collection's store (:attr:`l2_is_the_store`) and refused
            the delete; the row is still there for every other replica
        :raises GenerationUnavailableError: when a switched-on collection
            (:attr:`write_generation`) deleted the row and could not advance
            its write generation; the row is gone from every tier and the
            eviction was broadcast
        :raises RestrictedDeleteError: with ``conn``, when a live child a declared ``RESTRICT`` / ``NO ACTION``
            foreign key names still names a stamped row
        """
        self._set_span_table()
        if conn is not None:
            return await self._delete_joined(entity_id, conn)
        if self.writes_l2_first:
            return await self._delete_l2_first(entity_id)
        # read before it goes, and only when the message must carry columns of it
        row = await self._row_before_delete(entity_id)
        # the rows the database's foreign-key actions will rewrite, read while they still name it
        cascaded = await self.delete_cascaded([entity_id])
        # a stamped table's delete marks its row gone in place: no foreign-key action runs in the database, so 3tears
        # takes each declared one itself (refused before anything is written, when one cannot be taken)
        gone_mark = self._marks_gone()
        if gone_mark:
            # nor does the database's RESTRICT / NO ACTION guard: a row its live children name is refused here
            await refuse_restricted_delete(self, [entity_id])
            refuse_unappliable_cascade(self, cascaded)
        if self._write_buffer is not None:
            await self._write_buffer.remove(self.table_name, entity_id)
        s_min: int | None = None
        # however it ends: a delete (or its transaction's commit) whose reply never came is announced, the rows its
        # foreign-key actions reach with it, before its error is raised (_write_heard)
        async with self._write_heard([entity_id], [row], cascaded=cascaded):
            if gone_mark and any(rows.keys for rows in cascaded):
                s_min = await self._mark_gone_after_cascades(entity_id, row, cascaded)
            else:
                await self.delete_from_store(entity_id)
        # a transaction's stamps are its commit's: every record its advances write names its lowest (a one-statement
        # delete's record names its own statement's stamp instead)
        with naming_commit_s_min(s_min) if s_min is not None else nullcontext():
            bump = await self._bump_generation([self.changed_row(entity_id, row)])
            self._evict_l1(entity_id)
            await self._delete_from_l2(entity_id)
            await self._announce_row(entity_id, bump=bump, row=row)
            try:
                await announce_delete_cascade(self, cascaded)
            except GenerationUnavailableError:
                # the row's own failure, when there is one, is the one raised
                if bump.failure is None:
                    raise
        if bump.failure is not None:
            raise bump.failure
        return True

    async def _delete_joined(self, entity_id: Any, conn: Any) -> bool:
        """:meth:`delete` on the caller's transaction: what a delete of its own writes, on ``conn``, its announcement
        owed to the transaction's commit (:meth:`CallerTransaction.after_commit`).

        :param entity_id: pk value (single-pk) or tuple of pk values in declared column order (composite-pk)
        :ptype entity_id: Any
        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``
        :ptype conn: Any
        :return: always ``True``
        :rtype: bool
        :raises ValueError: when no ``CallerTransaction`` is open on ``conn``, or the collection cannot delete on a
            caller's connection, deletes its own way, writes L2 first, defers its L3 writes or caches absences
        :raises RestrictedDeleteError: when a live child a declared ``RESTRICT`` / ``NO ACTION`` foreign key names
            still names a stamped row
        """
        # what the direct delete does that a caller's transaction cannot keep: each refused here, before anything is
        # read or written, for every collection
        self._refuse_joined_delete()
        transaction = CallerTransaction.join(conn, writer=f"{type(self).__name__}.delete")
        if self.writes_l2_first or self._defers_l3_writes:
            raise ValueError(
                f"{type(self).__name__}.delete(conn=...): {self.table_name} commits L2-first or defers its L3 writes, "
                f"so its delete is no L3 write a caller's transaction can hold"
            )
        if self._negative_cache_writes_advance:
            # as a save joined to a caller's transaction is refused: the generation must advance after the commit,
            # which only the collection's own write can guarantee
            raise ValueError(
                f"{type(self).__name__}.delete(conn=...): {self.table_name} caches absences, which a write must "
                f"advance as it commits, so its delete cannot join a caller's transaction"
            )
        if self._write_buffer is not None:
            await self._write_buffer.remove(self.table_name, entity_id)
        # read before anything is written, as a delete of its own reads them, but on conn: the row, when its message
        # carries columns of it, and the rows the foreign-key actions reach while they still name it. On the pool a
        # row or child the transaction wrote before the delete is not there yet, and would be left live
        row = await self.fetch_from_store_in_transaction(entity_id, conn=conn) if self.invalidation_columns else None
        cascaded = await self.delete_cascaded([entity_id], conn=conn)
        gone_mark = self._marks_gone()
        if gone_mark:
            # the database's RESTRICT / NO ACTION guard, which a gone mark never runs, refused before any write
            await refuse_restricted_delete(self, [entity_id], conn=conn)
            refuse_unappliable_cascade(self, cascaded)

        async def announce() -> None:
            await self._announce_joined_delete(entity_id, row, cascaded)

        # owed before anything is sent, as an enrolled key is: a COMMIT never answered is announced too
        transaction.after_commit(announce)
        # out of this process's L1 now, as a save joined to the transaction leaves it: the row is not final until the
        # transaction ends, so no cache may keep it
        self._evict_l1(entity_id)
        with self._naming_changed([self.changed_row(entity_id, row)]):
            if gone_mark:
                # children before the parent, each statement's stamp from the transaction's rising clock
                # (_mark_gone_after_cascades says why)
                await apply_delete_cascade(self, cascaded, conn=conn)
                await self.mark_gone_in_store(entity_id, conn=conn)
            else:
                await self.delete_from_store_on(entity_id, conn=conn)
        return True

    def _refuse_joined_delete(self) -> None:
        """refuse a delete on a caller's transaction that would not be the collection's own delete.

        A collection with no :meth:`delete_from_store_on` of its own cannot delete on ``conn``; one that overrides
        :meth:`delete_from_store` below the class whose :meth:`delete_from_store_on` it inherits deletes its own way,
        which a delete on ``conn`` cannot know, so it would skip what the override does.

        :return: nothing
        :rtype: None
        :raises ValueError: when either holds
        """
        on_owner = next(klass for klass in type(self).__mro__ if "delete_from_store_on" in vars(klass))
        if on_owner is BaseCollection:
            raise ValueError(
                f"{type(self).__name__} cannot delete inside a caller's transaction (conn=): it has no "
                f"delete_from_store_on"
            )
        store_owner = next(klass for klass in type(self).__mro__ if "delete_from_store" in vars(klass))
        if store_owner is not on_owner and issubclass(store_owner, on_owner):
            raise ValueError(
                f"{type(self).__name__} deletes its own way (it overrides delete_from_store), so a delete cannot "
                f"join a caller's transaction (conn=)"
            )

    async def _announce_joined_delete(
        self, entity_id: Any, row: dict[str, Any] | None, cascaded: Sequence[CascadedRows]
    ) -> None:
        """announce a delete joined to a caller's transaction once its COMMIT landed: the row evicted from every tier
        and broadcast in one advance (:meth:`invalidate_cache_many`, as the transaction settles its enrolled keys), then
        every row its foreign-key actions reached, through each one's collection (``announce_delete_cascade``).

        :param entity_id: the deleted key
        :ptype entity_id: Any
        :param row: the row as read before the delete, for its message's columns
        :ptype row: dict[str, Any] | None
        :param cascaded: the rows its foreign-key actions reached
        :ptype cascaded: Sequence[CascadedRows]
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when a write generation could not be advanced; every row was still
            announced
        """
        failure: GenerationUnavailableError | None = None
        try:
            await self.invalidate_cache_many([entity_id], rows=[row])
        except GenerationUnavailableError as exc:
            failure = exc
        try:
            await announce_delete_cascade(self, cascaded)
        except GenerationUnavailableError as exc:
            # the row's own failure, when there is one, is the one raised
            failure = failure or exc
        if failure is not None:
            raise failure

    async def delete_from_store_on(self, entity_id: Any, *, conn: Any) -> None:
        """delete one row from L3 by primary key on the caller's transaction: :meth:`delete_from_store`, joined to
        ``conn``. What :meth:`delete` with ``conn`` writes for a table that is not stamped (a stamped one's row is
        marked gone, :meth:`mark_gone_in_store`). The database's own foreign-key actions run inside the transaction.

        :param entity_id: pk value (single-pk) or tuple of pk values (composite-pk)
        :ptype entity_id: Any
        :param conn: the caller's connection, its transaction opened by ``CallerTransaction``
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises ValueError: on a collection whose store cannot delete on a caller's transaction
        """
        del entity_id, conn
        raise ValueError(f"{type(self).__name__} cannot delete inside a caller's transaction (conn=)")

    async def _mark_gone_after_cascades(
        self, entity_id: Any, row: dict[str, Any] | None, cascaded: Sequence[CascadedRows]
    ) -> int | None:
        """a stamped parent's delete that reaches children: each declared foreign-key action taken first
        (:func:`~threetears.core.collections.delete_cascade.apply_delete_cascade`), then the parent marked gone
        (:meth:`mark_gone_in_store`), in one transaction.

        WHY children first: each statement draws its stamp from the transaction's clock, which only rises, so every
        child's epoch is at most its parent's. Quiet-time cleanup removes a gone row once its epoch is below the
        restore window's floor; with the parent stamped last, the floor reaches the children no later than the parent.
        Marked the other way round, the floor could pass a parent while its gone child was still above it, and under a
        ``NO ACTION`` foreign key cleanup's delete of the parent failed on the child. WHY one transaction: a failure
        leaves neither half, never a parent gone with its grants still granting, nor grants gone under a live parent.

        :param entity_id: the parent's key
        :ptype entity_id: Any
        :param row: the parent row as read before the delete, for its change record's columns
        :ptype row: dict[str, Any] | None
        :param cascaded: what :func:`~threetears.core.collections.delete_cascade.read_delete_cascade` read
        :ptype cascaded: Sequence[CascadedRows]
        :return: the transaction's lowest stamp, which every record of its advances names (None when it stamped none)
        :rtype: int | None
        """
        pool = self.required_l3_pool
        # named on every request by the caller's _write_heard (delete)
        async with pool.acquire() as conn, CallerTransaction(conn) as transaction:
            await apply_delete_cascade(self, cascaded, conn=conn)
            await self.mark_gone_in_store(entity_id, conn=conn)
        return transaction.s_min

    async def mark_gone_in_store(self, entity_id: Any, *, conn: Any = None) -> None:
        """mark one stamped row (``ROW_STAMPED``) gone in place in L3: its gone flag set and its epoch risen past a
        fresh stamp, drawn from ``conn``'s transaction when it joins one (``CallerTransaction.stamp_for``). What a
        stamped collection's delete writes in place of a ``DELETE``.

        :param entity_id: pk value (single-pk) or tuple of pk values (composite-pk)
        :ptype entity_id: Any
        :param conn: the connection of the caller's transaction, or None for one statement on the pool
        :ptype conn: Any
        :return: nothing
        :rtype: None
        :raises NotImplementedError: on a collection whose table is not stamped
        """
        raise NotImplementedError(f"{type(self).__name__}: {self.table_name} is not stamped (ROW_STAMPED)")

    async def delete_cascaded(self, entity_ids: Sequence[Any], *, conn: Any = None) -> list[CascadedRows]:
        """the rows of other tables a delete of ``entity_ids`` reaches, read before it: what the database's foreign-key
        actions would take, so a stamped delete (a gone mark, an ``UPDATE`` no foreign key fires on) takes each itself,
        children before the parent in one transaction (:meth:`_mark_gone_after_cascades`), and announces each
        (``announce_delete_cascade``). By default the collection's declared actions (:attr:`delete_cascades`,
        ``read_delete_cascade``); a collection that reads its cascade its own way (``GroupCollection``) answers it here.

        :param entity_ids: the keys about to be deleted
        :ptype entity_ids: Sequence[Any]
        :param conn: the caller's connection when the delete joins its transaction (``delete(conn=...)``): read on it,
            so rows the transaction wrote before the delete are found; None for the collection's L3
        :ptype conn: Any
        :return: the rows reached, one entry per (action, table)
        :rtype: list[CascadedRows]
        """
        return await read_delete_cascade(self, entity_ids, conn=conn)

    def _marks_gone(self) -> bool:
        """whether this collection's delete marks its row gone in place (a stamped table, ``ROW_STAMPED``) rather than
        deleting it, so no foreign-key action of the database runs for it.

        :return: whether it does
        :rtype: bool
        """
        schema = getattr(self, "schema", None)
        return bool(getattr(schema, "stamps_epoch", False)) and not getattr(schema, "versioned", False)

    @traced()
    async def l2_cas_mutate(
        self,
        entity_id: Any,
        mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]],
        *,
        max_retries: int = 8,
    ) -> CasMutation:
        """atomically read-modify-write one entity's L2 value under revision CAS.

        the framework's optimistic-lock fence lives in the L3 write
        path (:meth:`save_to_store` returning ``0`` rows), so an
        L1+L2-only collection (no L3 pool) has no ``save_entity``-level
        CAS for atomically mutating a single value. this primitive
        fills that gap: it compare-and-swaps the entity's single L2
        (NATS-KV) value directly, using the wrapper's documented
        revision primitives, then reconciles L1 and fires the cross-pod
        invalidation. it operates on exactly one pk-keyed value (not a
        key-listing), so it stays within the pk-keyed collection
        contract.

        the ``mutate`` callback receives the current row dict (or
        ``None`` when the value is absent) and returns
        ``(action, new_row)``:

        - ``("noop", None)`` -- nothing to do; returns without writing.
        - ``("delete", *)`` -- CAS-delete the value (e.g. the last
          member left). ``new_row`` is ignored. deleting an
          already-absent value is a successful idempotent no-op, so a
          callback may return ``"delete"`` on a ``None`` row without
          special-casing. **Refused on a collection with an L3 pool**,
          see below.
        - ``("upsert", new_row)`` -- create-if-absent (so a racing
          creator loses the row) when the value was absent, else
          CAS-update against the read revision. ``new_row`` MUST be
          non-``None``.

        ``date_created`` / ``date_updated`` are stamped on an upsert
        consistently with :meth:`save_entity` (``date_created`` only
        when the value is newly created; ``date_updated`` on every
        upsert). the callback MUST be **idempotent and side-effect
        free** -- it is re-invoked from the freshly-read state on every
        retry.

        **On a collection with an L3 pool**, the same compare-and-swap is
        the concurrency fence and L3 is the durable record behind it:

        - when L2 holds no live row -- a wiped broker, a cold key, an
          absent-marker -- the callback is shown L3's row, so a counter
          continues from its durable value rather than restarting at zero;
        - the won result is persisted per :attr:`l3_write_policy`:
          synchronously before this returns, or through the write buffer;
        - every persist carries the ORDER its swap won -- the L2 revision,
          and the creation time of the L2 stream that revision belongs to
          (:mod:`threetears.core.collections.l2_order`) -- and lands in L3
          only over a row with an older stored order. Two winners of
          consecutive revisions persist independently and can reach L3 in
          either order; the fence is what makes L3 end on the later one
          either way. A persist refused because a newer order is already
          stored is not an error: the later swap built on this one, so its
          row already carries this change. The creation time is what keeps
          the order monotonic across a broker restart, which recreates the
          bucket with its revisions back at 1;
        - so the collection must persist the order
          (:attr:`persists_l2_order`: the ``l2_epoch`` and ``l2_revision``
          columns, and :meth:`save_ordered_to_store`). One that does not is
          refused before L2 is touched: an unfenced persist is the data loss
          this exists to prevent, not a degraded mode of it;
        - a ``"delete"`` is refused, before L2 is touched. Removing the row
          from L3 leaves nothing to carry an order, so a persist of an earlier
          winner still in flight -- a held connection, another replica's
          write buffer -- would land afterwards and resurrect the row, and the
          next mutation would seed from it. Express removal as an upsert the
          reads treat as absent instead: an expiry in the past on a collection
          that declares :attr:`expires_at_column`, or an empty state. That row
          keeps its order, so a late persist is refused;
        - a collection that caches absences advances its write generation
          after a synchronous persist, as :meth:`save_entity` does, and
          raises if it cannot once L1 and the broadcast have run;
        - a persist that fails withdraws the won L2 value (deleted at the
          revision it won) before the error propagates, so a retry does not
          see a write it was told failed;
        - the invalidation broadcast tells peers sharing this registry's L2
          scope to keep the key, which already holds the newest value.

        **What L3 guarantees, exactly.** L3 holds, for each row, the result of
        the latest swap whose persist has landed, and never goes back to an
        earlier one. When L2 then loses the key, the next mutation continues
        from that row, so nothing that reached L3 is lost. What had not yet
        reached L3 when L2 lost the key is lost: under ``"write_behind"`` that
        is up to one flush interval of changes, the trade
        :attr:`l3_write_policy` states for data like attempt counters; under
        ``"synchronous"`` it narrows to a swap whose persist was still in
        flight at the instant the broker restarted.

        The fence is one scoped L2 key, so a three-tier compare-and-swap row
        is mutated by one principal's replicas; two principals would each
        hold their own key and overwrite each other in L3. Mutate such a row
        only through this method: an unfenced :meth:`save_entity` on the
        same row invalidates the key for every peer, and stores no order.

        **The one sanctioned second writer shares the owner's scope.** A
        principal granted write on another principal's rows -- a tool pod
        granted write on an agent's tables -- does not build its registry
        from its own scope. It builds it from the OWNER's id:
        ``kv_key_scope_for(Principal.AGENT_POD, agent_id=owner)`` for the L2
        scope, and the owner's namespace for its L3 backend, both derived
        from that one id. Its swaps then compare against the owner's key, so
        the two writers share one revision fence and neither overwrites the
        other; the invalidation it publishes names that shared scope, so the
        owner's replicas keep the key rather than evicting it. It still
        authenticates as itself, so L3 refuses it without the grant and the
        write audit names it, not the owner. A writer that keys on its own
        scope instead is the two-principal case above, so derive both halves
        in one place rather than at two call sites that can name two owners.

        **L1-only fallback**: when no NATS client is wired
        (:meth:`_ensure_kv` is ``None`` -- unit / single-pod), there is
        no cross-pod contention to CAS against, so the method degrades
        to a single uncontended read-modify-write via :meth:`get` /
        :meth:`save_entity` / :meth:`delete`.

        **deliberately NOT degrade-on-KvError, unlike its L1+L2+L3
        siblings**: :meth:`_get_from_l2`/:meth:`_save_to_l2`/
        :meth:`_delete_from_l2` catch :class:`KvError` from
        :meth:`_ensure_kv` (bucket resolution) the same as from the
        op itself, because L3 remains the durable source of truth
        behind them -- an L2 outage there is a cache miss, not data
        loss. this method has no such backstop: for the L1+L2-only
        collections it targets (e.g. ``channels/presence``'s room
        membership), L2 **is** the source of truth, so a bucket-open
        failure here is a real write/read failure, not best-effort
        cache noise, and MUST propagate rather than silently no-op a
        membership change that never actually happened.

        :param entity_id: pk value (single-pk) or tuple of pk values in
            declared column order (composite-pk)
        :ptype entity_id: Any
        :param mutate: pure callback computing the next value from the
            current row (or ``None`` when absent)
        :ptype mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]]
        :param max_retries: how many times to retry on a CAS conflict
            before surfacing the error
        :ptype max_retries: int
        :return: what was done, and the row written -- on a collection with
            an L3 pool, carrying the order its swap won
        :rtype: CasMutation
        :raises ConcurrentModificationError: when the retry budget is
            exhausted (a genuine livelock, never the common case)
        :raises KvError: on any L2 transport failure, including
            during bucket resolution -- intentionally not swallowed,
            see the note above
        :raises RuntimeError: when a synchronous L3 persist affects no row
            and no newer order is stored in its place; L2 is withdrawn first,
            as for any persist failure
        :raises GenerationUnavailableError: when a collection that caches
            absences persisted the result but could not advance its write
            generation
        :raises ValueError: on a collection with an L3 pool whose every L3
            write is fenced (``cas_null_safe``), or that does not persist the
            L2 order, before L2 is touched; on a ``"delete"`` there, before L2
            is touched; and there on an ``"upsert"`` whose row leaves any column
            for the database to decide (:meth:`columns_decided_by_store`), before
            L2 is touched
        :raises L2EpochRegressedError: when L3 holds the row under an order
            later than anything the current bucket can write, before L2 is
            touched
        """
        self._set_span_table()
        kv = await self._ensure_kv()
        if kv is None:
            return await self._l1_only_cas_mutate(entity_id, mutate)
        ordered = self.l3_pool is not None
        if ordered:
            self._refuse_unfenceable_cas()

        key = self._l2_access_key(entity_id)
        # read once, BEFORE any write: a bucket recreated after this read can only make the order
        # computed from it too low, never too high -- and the won write re-reads it to catch that.
        epoch = await self._l2_epoch(kv) if ordered else None
        for attempt in range(max_retries):
            entry = await kv.get_entry(key=key)
            if entry is None:
                row: dict[str, Any] | None = None
                revision: int | None = None
            else:
                raw_bytes, revision = entry
                try:
                    decoded = await self._decoded_l2_value(raw_bytes)
                    # an absent-marker is no prior row; its revision is kept so the write below
                    # compare-and-swaps the marker away rather than creating over it.
                    row = None if isinstance(decoded, _AbsentMarker) else decoded
                except CorruptCacheEntry as exc:
                    # Treated as no prior row, but the REVISION is kept deliberately. The write
                    # below then takes the `update` branch and compare-and-swaps the corrupt
                    # entry away at the revision that held it, which self-heals the key.
                    # Dropping the revision too would take the `create` branch against a key
                    # that exists, fail, and retry until the attempt budget ran out.
                    log.warning(
                        "L2 entry could not be decoded; replacing it in this CAS round",
                        extra={
                            "extra_data": {
                                "entity_id": str(entity_id),
                                "table": self.table_name,
                                "column": exc.column,
                            },
                        },
                    )
                    row = None

            if row is not None and self._row_is_expired(row):
                row = None
            if row is None and self.reads_l2_first and not await self.l2_first_support.complete():
                # L2 is this table's record and does not hold it complete: "no row" would be a guess
                raise L2LostError(f"{self.table_name}: L2 does not hold the table complete; {entity_id!s} is unknown")
            if row is None and ordered and not self.reads_l2_first:
                # L2 holds no live row, but L3 is the source of truth: a wiped broker must not reset
                # a counter to zero. no separate seeding write -- the create below converges, since
                # a racing seeder that lands first makes it fail and the next round reads L2.
                seeded = await self.fetch_from_store(entity_id)
                row = None if seeded is None or self._row_is_expired(seeded) else seeded
                if seeded is not None:
                    assert epoch is not None  # narrow: read above whenever ordered
                    epoch = await self._refuse_regressed_epoch(kv, entity_id, seeded, epoch)

            action, new_row = mutate(row)
            if action == "noop":
                return CasMutation(action="noop", row=None)
            if action == "delete" and ordered:
                raise ValueError(
                    f"{type(self).__name__} persists compare-and-swap rows to L3, where a delete cannot be "
                    f"fenced: an earlier winner's persist still in flight would land after it and resurrect "
                    f"the row. Upsert a row the reads treat as absent instead -- an expiry in the past, or "
                    f"an empty state -- which keeps its order in L3"
                )

            now = datetime.now(UTC)
            ok: bool
            won_revision: int | None = None
            payload = b""
            if action == "delete":
                ok = await kv.delete(key=key, revision=revision)
            else:
                assert new_row is not None, "'upsert' action must carry a non-None new_row"
                new_row["date_updated"] = now
                # a row new to every tier is stamped now; one seeded from L3, or rewritten by a
                # callback that dropped the field, keeps the creation time it already had.
                new_row.setdefault("date_created", now if row is None else row.get("date_created", now))
                if ordered:
                    # the L2 value is written before its own revision exists, so it carries no
                    # order; the order is stamped on the row once the swap has won.
                    new_row = without_l2_order(new_row)
                # L2 takes the row before L3 does, so it must already be the row L3 will hold.
                new_row = self._write_ahead_row(new_row)
                lifetime = self._l2_entry_lifetime(new_row)
                # as in _save_to_l2: the ttl keyword is sent only when this table declares an
                # expiry, so a bucket shim that predates per-entry lifetimes still satisfies the
                # call a non-expiring collection makes.
                payload = self.encode_l2_entry(new_row)
                timed = {} if lifetime is None else {"ttl": lifetime}
                if revision is None:
                    # value absent: create-if-absent so a racing creator loses.
                    won_revision = await kv.create(key=key, value=payload, **timed)
                else:
                    won_revision = await kv.update(key=key, value=payload, revision=revision, **timed)
                ok = won_revision is not None

            if not ok:
                if attempt == max_retries - 1:
                    raise ConcurrentModificationError(self.table_name, entity_id, datetime.min)
                log.info(
                    "L2 CAS conflict; retrying",
                    extra={
                        "extra_data": {
                            "entity_id": str(entity_id),
                            "table": self.table_name,
                            "attempt": attempt + 1,
                            "action": action,
                        }
                    },
                )
                await asyncio.sleep(random.uniform(0, _CAS_RETRY_BACKOFF_SECONDS))  # noqa: S311 - jitter, not security
                continue

            # CAS won: the L2 revision was the fence. persist to L3 (when there is one) only now,
            # so a write that lost the race is never persisted; then reconcile L1 and notify peers.
            if ordered and new_row is not None:
                assert epoch is not None and won_revision is not None  # narrow: an ordered upsert that won
                order = await self._won_order(entity_id, key, epoch, won_revision, payload)
                new_row = with_l2_order(new_row, order)
            try:
                bump = await self._persist_cas_result(entity_id, action, new_row)
            # BaseException, not Exception: a persist cancelled mid-write leaves L2 holding a value
            # the caller is told did not complete, as any failure does, and CancelledError is not an
            # Exception.
            except BaseException as exc:  # prawduct:allow prawduct/broad-except -- compensates L2 for any persist failure, then re-raises it unchanged
                await self._withdraw_unpersisted_cas(entity_id, key, action, won_revision, exc)
                raise
            if action == "delete":
                self._evict_l1(entity_id)
            else:
                assert new_row is not None  # narrow: "upsert" always carries a row
                if self._l1 is not None:
                    # an ordered swap reaches this line only after the persist's round trip, and a
                    # swap whose table keeps its generation in L2 only after advancing it there; a
                    # later swap can complete inside either: this replica's own, or a peer's whose
                    # broadcast already evicted this L1. Caching this row then would leave L1 behind
                    # L2 with nothing left to evict it, and no missed broadcast for a catch-up to
                    # find, so it is cached only while L2 still holds it; otherwise the key is dropped
                    # and the next read takes the newer value from L2. No await separates the check
                    # from the write, so nothing lands between.
                    assert won_revision is not None  # narrow: an upsert that won
                    # a read of the key in flight here read it before this swap, so it must not
                    # cache what it read: the swap is recorded on the fence as it lands in L1.
                    awaited_since_won = ordered or self.keeps_write_generation_in_l2
                    if not awaited_since_won or await self._swap_still_current(entity_id, key, won_revision, payload):
                        self._l1_fence.changed(self._fence_key(entity_id))
                        if self._keeps_off_loop(new_row):
                            # a large row of a key-pure collection: kept on a thread, and deleted
                            # again if an eviction or write of the key lands while it is written
                            await self._keep_swap_off_loop(entity_id, new_row)
                        else:
                            self._l1_upsert(new_row, self.primary_key_columns)
                    else:
                        self._evict_l1(entity_id)
                self._clear_l1_marker(entity_id)
            await self._announce_row(entity_id, l2_key_current=True, bump=bump, row=new_row)
            if bump.failure is not None:
                raise bump.failure
            outcome: CasMutation
            if action == "delete":
                outcome = CasMutation(action="deleted", row=None)
            else:
                outcome = CasMutation(action="created" if row is None else "updated", row=new_row)
            return outcome
        raise AssertionError("unreachable: every CAS round either returns or retries within the budget")

    def _refuse_unfenceable_cas(self) -> None:
        """refuse, before L2 is touched, a compare-and-swap whose L3 persist cannot be ordered.

        :return: nothing
        :rtype: None
        :raises ValueError: when every L3 write is fenced (``cas_null_safe``), or the collection
            does not persist the L2 order
        """
        if self.emits_cas_fence:
            # the persist carries no fence value, so a fenced table would refuse every update
            # after the first -- having already let L2 advance.
            raise ValueError(
                f"{type(self).__name__} fences every L3 write (cas_null_safe), so l2_cas_mutate cannot "
                f"persist to it: the L2 revision is this method's fence and the persist is unfenced"
            )
        if not self.persists_l2_order:
            raise ValueError(
                f"{type(self).__name__} has an L3 pool but does not persist the L2 order its swaps win "
                f"({L2_ORDER_COLUMNS[0]} TIMESTAMPTZ and {L2_ORDER_COLUMNS[1]} BIGINT, written through "
                f"save_ordered_to_store). Without them two winners persisting in reverse leave L3 on the "
                f"earlier row, and a broker restart then loses the later change. Declare both columns "
                f"(threetears.core.collections.schema_backed.l2_order_columns()) and migrate the table "
                f"(threetears.core.collections.l2_order.l2_order_migration_statements(), then backfill_l2_order())"
            )

    async def _l2_epoch(self, kv: KvBucketLike) -> datetime:
        """the bucket's creation time as this collection last read it on ``kv``, read fresh when it has none.

        :param kv: the bucket the swap runs on
        :ptype kv: KvBucketLike
        :return: the creation time; never later than the stream's, since a recreated stream is younger
        :rtype: datetime
        :raises KvError: when the bucket cannot be read
        """
        held = self._l2_epoch_read
        epoch = held[1] if held is not None and held[0] is kv else await self._read_l2_epoch(kv)
        return epoch

    async def _read_l2_epoch(self, kv: KvBucketLike) -> datetime:
        """the bucket's creation time, read from the server and remembered for the next swap.

        :param kv: the bucket
        :ptype kv: KvBucketLike
        :return: the creation time
        :rtype: datetime
        :raises KvError: when the bucket cannot be read
        """
        epoch = await kv.date_created()
        self._l2_epoch_read = (kv, epoch)
        return epoch

    async def _refuse_regressed_epoch(
        self, kv: KvBucketLike, entity_id: Any, stored: dict[str, Any], epoch: datetime
    ) -> datetime:
        """refuse a swap whose every possible order is older than the one L3 already holds.

        ``epoch`` may be a remembered read, too low when the bucket was recreated since: before
        refusing, the creation time is read afresh, and only a stream truly older than the stored
        order is refused.

        :param kv: the bucket the swap runs on
        :ptype kv: KvBucketLike
        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param stored: the row L3 holds
        :ptype stored: dict[str, Any]
        :param epoch: the bucket's creation time as read before the swap
        :ptype epoch: datetime
        :return: the creation time the swap runs under: ``epoch``, or the fresh read when one was made
        :rtype: datetime
        :raises L2EpochRegressedError: when the stored order's epoch is later than the bucket's
        """
        stored_order = l2_order_of(stored)
        if stored_order is not None and stored_order.epoch > epoch:
            epoch = await self._read_l2_epoch(kv)
            if stored_order.epoch > epoch:
                raise L2EpochRegressedError(self.table_name, entity_id, stored_order.epoch, epoch)
        return epoch

    async def _won_order(self, entity_id: Any, key: str, epoch: datetime, won_revision: int, payload: bytes) -> L2Order:
        """the order a won swap holds: its revision, and the creation time of the stream it landed in.

        ``epoch`` was read before the swap. When the bucket's creation time is unchanged now, the
        swap landed in that stream. When it moved, the bucket was recreated around the swap and
        either stream could hold it; the key is read back, and when it still holds this swap's
        value at this swap's revision the swap is in the current stream. Otherwise the earlier time
        is kept: either the swap's stream died with the swap in it, and that time is the true one,
        or a later swap in the new stream has already built on this one and carries it into L3.
        Never guessing the later time is what matters: an order too high would outrank the new
        stream's writes, which restart at revision 1, and refuse them in L3.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param key: the scoped L2 key the swap won
        :ptype key: str
        :param epoch: the bucket's creation time read before the swap
        :ptype epoch: datetime
        :param won_revision: the revision the swap produced
        :ptype won_revision: int
        :param payload: the bytes the swap wrote
        :ptype payload: bytes
        :return: the swap's order
        :rtype: L2Order
        :raises KvError: when the bucket cannot be read
        """
        kv = await self._ensure_kv()
        assert kv is not None  # narrow: only reached after a swap won on this bucket
        # always fresh: this read, not the one before the swap, is what catches a recreated stream
        current = await self._read_l2_epoch(kv)
        chosen = epoch
        if current != epoch:
            entry = await kv.get_entry(key=key)
            if entry is not None and entry == (payload, won_revision):
                chosen = current
            log.info(
                "L2 bucket was recreated around a compare-and-swap; its order uses the stream it landed in",
                extra={
                    "extra_data": {
                        "entity_id": str(entity_id),  # convert at border: log extra_data field
                        "table": self.table_name,
                        "epoch_before": epoch.isoformat(),
                        "epoch_after": current.isoformat(),
                        "chosen": chosen.isoformat(),
                    }
                },
            )
        return L2Order(epoch=chosen, revision=won_revision)

    async def _swap_still_current(self, entity_id: Any, key: str, won_revision: int, payload: bytes) -> bool:
        """whether L2 still holds exactly the value a won swap wrote, at the revision it won.

        Asked after an ordered swap's persist, before its row is cached in L1: anything else in the
        key -- a later swap's value, or no value -- means the row is no longer the newest, and
        caching it would serve the older value on this replica until something evicted it. A
        failed read answers ``False``: the swap has already won and persisted, so the mutation must
        not be reported failed, and leaving L1 empty is always correct because the next read goes
        to L2.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order, for the log
        :ptype entity_id: Any
        :param key: the scoped L2 key the swap won
        :ptype key: str
        :param won_revision: the revision the swap produced
        :ptype won_revision: int
        :param payload: the bytes the swap wrote
        :ptype payload: bytes
        :return: ``True`` only when the key still holds this swap's value at this swap's revision
        :rtype: bool
        """
        current = False
        try:
            kv = await self._ensure_kv()
            if kv is not None:
                current = await kv.get_entry(key=key) == (payload, won_revision)
        except KvError as exc:
            # never raised, even where L2 is the store: the swap already won and persisted, so the
            # mutation must not read as failed, and an empty L1 sends the next read to L2 itself.
            degrade_l2(
                exc,
                table=self.table_name,
                op="get",
                what="L2 read after a compare-and-swap failed; its row is not cached in L1 and the next read goes to L2",
                entity_id=entity_id,
            )
        return current

    async def _withdraw_unpersisted_cas(
        self,
        entity_id: Any,
        key: str,
        action: Literal["upsert", "delete"],
        won_revision: int | None,
        persist_error: BaseException,
    ) -> None:
        """take back a won compare-and-swap whose L3 persist failed.

        The caller is about to be told the write failed, so L2 must not keep answering with it: a
        retried claim would read "already claimed" and skip its work, and a retried increment
        would count twice. The upsert is withdrawn by deleting the key at the revision it won,
        not by restoring the prior bytes: with an L3 pool behind it an absent L2 entry is always
        a correct state, since the next read or mutation starts from L3, which never took the
        write. A failed delete needs nothing: its L2 entry is already absent and L3 still holds
        the row.

        When the delete at that revision fails, another writer has already compare-and-swapped
        on top of the unpersisted value and its own persist carries it forward; that is logged,
        not repaired.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param key: the scoped L2 key the mutation won
        :ptype key: str
        :param action: the action that won in L2
        :ptype action: str
        :param won_revision: the L2 revision the upsert produced, ``None`` for a delete
        :ptype won_revision: int | None
        :param persist_error: why the persist failed, for the log
        :ptype persist_error: BaseException
        :return: nothing
        :rtype: None
        """
        withdrawn = False
        withdraw_error: str | None = None
        remedy = "retry the mutation once L3 accepts writes"
        if action == "upsert" and won_revision is not None:
            try:
                kv = await self._ensure_kv()
                withdrawn = kv is not None and await kv.delete(key=key, revision=won_revision)
            except KvError as exc:
                withdraw_error = str(exc)
            if withdraw_error is not None:
                remedy = "L2 still holds the unpersisted value: delete the key, or retry once L2 and L3 are reachable"
            elif not withdrawn:
                remedy = "a later compare-and-swap already built on this value in L2, and its persist carries it"
        log.error(
            "L3 persist of a won L2 compare-and-swap failed; the write is reported failed",
            extra={
                "extra_data": {
                    "entity_id": str(entity_id),  # convert at border: log extra_data field
                    "table": self.table_name,
                    "action": action,
                    "error": f"{type(persist_error).__name__}: {persist_error}",
                    "l2_withdrawn": withdrawn,
                    "l2_withdraw_error": withdraw_error,
                    "remedy": remedy,
                }
            },
        )

    async def _persist_cas_result(
        self, entity_id: Any, action: Literal["upsert", "delete"], new_row: dict[str, Any] | None
    ) -> _Bump:
        """land a won compare-and-swap in L3, per this collection's L3 write policy.

        Nothing to persist without an L3 pool: there, L2 is the source of truth, the won swap is
        the commit, and a delete reaches this only there (:meth:`l2_cas_mutate` refuses one on a
        collection with an L3 pool). A write-behind upsert joins the write buffer, which keeps the
        newer order when two land on one row, and is flushed later, and the flush advances the
        generation for it; a synchronous one is written before this returns. Both are written
        fenced on the order the row carries.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param action: the action that won
        :ptype action: str
        :param new_row: the row written, for an upsert, carrying the order its swap won
        :ptype new_row: dict[str, Any] | None
        :return: the advance of the write generation this commit made, carrying a failure for the
            caller to raise once L1 and the broadcast have run
        :rtype: _Bump
        :raises RuntimeError: when a synchronous L3 write affects no row and no newer order is
            stored in its place
        """
        changed = [self.changed_row(entity_id, new_row, l2_key_current=True)]
        if self.l3_pool is None or action == "delete":
            return await self._bump_generation(changed)
        assert new_row is not None  # narrow: "upsert" always carries a row
        if self._defers_l3_writes:
            assert self._write_buffer is not None  # narrow: deferral requires one
            await self._write_buffer.add(self.table_name, entity_id, self._normalise_datetimes_for_write(new_row))
            return _NO_BUMP
        with self._naming_changed(changed):
            stored = await self.save_ordered_to_store(new_row)
            if stored == 0:
                stored = await self._persist_over_an_earlier_life(entity_id, new_row)
        if stored == 0:
            await self._confirm_superseded(entity_id, new_row)
            return _NO_BUMP
        return await self._bump_after_commit(changed)

    async def _persist_over_an_earlier_life(self, entity_id: Any, new_row: dict[str, Any], *, conn: Any = None) -> int:
        """persist a won swap that L3 refused, when the order that refused it is from before L2 was emptied.

        WHY: when every server of a NATS cluster restarts, a memory bucket is back empty under the creation time it
        had, so its revisions start again below those L3 holds under the same epoch. Each swap was then refused as
        superseded and reported as done, and the next loss of L2 brought the old row back.

        What tells the two apart is L2: a swap it still holds was superseded by nobody. It is this swap when the
        revision and the time of the change both match, since revisions repeat after a restart. Such a row is stored one
        revision above the order in its way, the least that lands. So of two swaps doing this at once the later one
        stays: the earlier is refused again, and finds L2 holding the later. L3 is read before L2 for the same
        reason. Until the bucket's revisions pass the stored one, each swap of such a row costs these reads again.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param new_row: the refused row, carrying its order; given the one it is stored under
        :ptype new_row: dict[str, Any]
        :param conn: the transaction handle the write joins
        :ptype conn: Any
        :return: rows affected; 0 when a later swap did supersede it
        :rtype: int
        :raises KvError: when L2 cannot say, so that the write is not called done
        :raises CorruptCacheEntry: when what L2 holds under the key cannot be read, for the same reason
        :raises ConcurrentModificationError: when other swaps of the row kept getting in the way
        """
        ours, kv = l2_order_of(new_row), await self._ensure_kv()
        if ours is None or kv is None:
            return 0
        key = self._l2_access_key(entity_id)
        # the base's own answers None for every row, which here would read as superseded and lose the swap
        reads_in_transaction = (
            type(self).fetch_from_store_in_transaction is not BaseCollection.fetch_from_store_in_transaction
        )
        for _ in range(_EARLIER_LIFE_ATTEMPTS):
            if conn is not None and reads_in_transaction:
                # what stands in the way may be this transaction's own, which no other connection sees
                stored = await self.fetch_from_store_in_transaction(entity_id, conn=conn)
            else:
                stored = await self.fetch_from_store(entity_id)
            theirs = None if stored is None else l2_order_of(stored)
            if stored is None or theirs is None or theirs < ours or theirs.epoch != ours.epoch:
                return 0
            if theirs == ours and _same_change(stored, new_row):
                # a write sent again after it had landed
                return 0
            entry = await kv.get_entry(key=key)
            if entry is None or entry[1] != ours.revision:
                return 0
            held = await self._decoded_l2_value(entry[0])
            if isinstance(held, _AbsentMarker) or not _same_change(held, new_row):
                return 0
            new_row.update(with_l2_order(new_row, L2Order(theirs.epoch, theirs.revision + 1)))
            rows = await self.save_ordered_to_store(new_row, conn=conn)
            if rows != 0:
                log.info(
                    "L2 was emptied and kept its creation time; a swap is stored above the order of before",
                    extra={
                        "extra_data": {
                            "entity_id": str(entity_id),  # convert at border: log extra_data field
                            "table": self.table_name,
                            "won": str(ours),
                            "stored": str(theirs),
                        }
                    },
                )
                return rows
        raise ConcurrentModificationError(self.table_name, entity_id, ours.epoch)

    async def _confirm_superseded(self, entity_id: Any, new_row: dict[str, Any]) -> None:
        """confirm that an ordered persist which wrote nothing was refused for a newer stored order.

        The ordered write affects no row in exactly one expected case: L3 already holds this row
        under a newer-or-equal order, because a later swap -- which built on this one -- persisted
        first. That is success, and it needs no write-generation advance: the later writer's
        commit advanced it. Anything else that affected no row is a write that went nowhere, and
        is raised as such.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared order
        :ptype entity_id: Any
        :param new_row: the row whose persist affected nothing, carrying its order
        :ptype new_row: dict[str, Any]
        :return: nothing
        :rtype: None
        :raises RuntimeError: when L3 holds no row, or holds one under an older order
        """
        ours = l2_order_of(new_row)
        stored = await self.fetch_from_store(entity_id)
        theirs = None if stored is None else l2_order_of(stored)
        if ours is None or theirs is None or theirs < ours:
            raise RuntimeError(
                f"{self.table_name}: persisting a won compare-and-swap for {entity_id!r} affected no L3 row, "
                f"and L3 holds no newer order in its place (stored order {theirs}, ours {ours})"
            )
        log.debug(
            "compare-and-swap persist superseded by a newer stored order; the later swap carries it",
            extra={
                "extra_data": {
                    "entity_id": str(entity_id),  # convert at border: log extra_data field
                    "table": self.table_name,
                    "ours": str(ours),
                    "stored": str(theirs),
                }
            },
        )

    async def _l1_only_cas_mutate(
        self,
        entity_id: Any,
        mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]],
    ) -> CasMutation:
        """uncontended read-modify-write fallback for :meth:`l2_cas_mutate`.

        used when no NATS client is wired (L1-only unit / single-pod
        mode): there is no cross-pod contention to CAS against, so a
        plain read-modify-write via :meth:`get` + :meth:`save_entity` /
        :meth:`delete` is correct, and those carry the L3 write and the
        write-generation advance with them. ``date_created`` /
        ``date_updated`` stamping is owned by :meth:`save_entity`, so this
        path does not re-stamp.

        :param entity_id: pk value (single-pk) or tuple of pk values
        :ptype entity_id: Any
        :param mutate: same callback contract as :meth:`l2_cas_mutate`
        :ptype mutate: Callable[[dict[str, Any] | None], tuple[Literal["upsert", "delete", "noop"], dict[str, Any] | None]]
        :return: what was done
        :rtype: CasMutation
        """
        entity = await self.get(entity_id)
        row = entity.to_dict() if entity is not None else None
        action, new_row = mutate(row)
        outcome: CasMutation
        if action == "noop":
            outcome = CasMutation(action="noop", row=None)
        elif action == "delete":
            await self.delete(entity_id)
            outcome = CasMutation(action="deleted", row=None)
        else:
            assert new_row is not None, "'upsert' action must carry a non-None new_row"
            if self.l3_pool is not None:
                # as l2_cas_mutate writes its row (_write_ahead_row): a column the callback leaves
                # out is written NULL, not kept, whichever path the collection takes
                new_row = self.complete_written_row(new_row)
            if entity is None:
                await self.save_entity(self.create(new_row))
            else:
                entity.set_data(new_row)
                await self.save_entity(entity)
            outcome = CasMutation(action="created" if entity is None else "updated", row=new_row)
        return outcome

    @traced()
    async def invalidate_cache(self, entity_id: Any) -> None:
        """delete from L1 and L2, signal other pods.

        :param entity_id: pk value (single-pk) or tuple of pk values in
            declared column order (composite-pk)
        :ptype entity_id: Any
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when a switched-on collection
            (:attr:`write_generation`) could not advance its write generation;
            the key has left L1 and L2 and the eviction was broadcast
        """
        self._set_span_table()
        # a caller evicts a key because a row changed where the collection did not see it, so on a
        # switched-on table this is a commit like any other and advances the generation for it.
        bump = await self._bump_generation([self.changed_row(entity_id)])
        await self._withdraw_from_caches(entity_id, bump=bump)
        if bump.failure is not None:
            raise bump.failure

    async def _withdraw_from_caches(
        self, entity_id: Any, *, bump: _Bump = _NO_BUMP, row: dict[str, Any] | None = None
    ) -> None:
        """drop one key from L1 and L2 and broadcast the eviction.

        What :meth:`invalidate_cache` does once it has advanced the generation, and all a write
        path does for a row it has to withdraw because its own L3 write did not land.

        :param entity_id: pk value (single-pk) or tuple of pk values in declared column order
        :ptype entity_id: Any
        :param bump: the advance of the write generation the row's commit made, when it made one
        :ptype bump: _Bump
        :param row: the row the write saw, for its invalidation columns
        :ptype row: dict[str, Any] | None
        :return: nothing
        :rtype: None
        """
        self._evict_l1(entity_id)
        await self._delete_from_l2(entity_id)
        await self._announce_row(entity_id, bump=bump, row=row)

    #: how many keys :meth:`invalidate_cache_many` settles at once on L2 and the bus
    INVALIDATE_CONCURRENCY: ClassVar[int] = 32

    #: after a table drop, how many keys read through from L3 since are remembered as trusted
    #: again (:meth:`drop_cached_table`). Past it the oldest is forgotten and distrusted once more,
    #: which costs that key one more L3 read and nothing else.
    L2_READ_THROUGH_LIMIT: ClassVar[int] = 10_000

    #: from this many keys an eviction a coroutine settles deletes from L1 on a worker thread, not
    #: the event loop (:meth:`_evict_l1_many_off_loop`); below it the thread costs more than the delete
    L1_EVICT_OFF_LOOP_KEYS: ClassVar[int] = 64

    async def invalidate_cache_many(
        self, entity_ids: Sequence[Any], *, rows: Sequence[dict[str, Any] | None] | None = None
    ) -> None:
        """delete many keys from L1 and L2 and signal other pods, as :meth:`invalidate_cache` does for one.

        Every key leaves this process's L1 at once. A collection with no NATS client has no L2 and
        no bus, so nothing more is done for the keys but drop this process's cached scans of the
        table (once, not per key) and tell the caches derived from it. With a bus, each key's L2
        delete goes, :attr:`INVALIDATE_CONCURRENCY` at a time, and then one broadcast names every key
        (:meth:`_publish_rows`).

        **One advance for the whole call.** On a switched-on collection (:attr:`write_generation`)
        the keys are one commit's rows -- a caller's transaction settling, a
        :meth:`bypassing_write` ending -- so the table's write generation advances once, and every
        message names that generation and the number of keys.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared column order
        :ptype entity_ids: Sequence[Any]
        :param rows: the row each write saw, in the order of ``entity_ids``, for the messages'
            invalidation columns; ``None``, or ``None`` in a key's place, when no row was seen
        :ptype rows: Sequence[dict[str, Any] | None] | None
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when a switched-on collection could not advance its
            write generation; every key has left L1 and L2 and every eviction was broadcast
        """
        self._set_span_table()
        await self._evict_l1_many_off_loop(entity_ids)
        if not entity_ids:
            return
        seen: Sequence[dict[str, Any] | None] = rows if rows is not None else (None,) * len(entity_ids)
        # with or without a bus: the caches this advance tells are other pods'.
        # the rows are an epoch's change only where the call advances a generation: a collection that
        # advances none is handed none, so evicting many keys builds nothing per key on the loop
        bump = await self._bump_generation(
            await self._changed_rows_off_loop(entity_ids, seen) if self.advances_write_generation else []
        )
        # the commit's epoch: the advance's own, or, for a table this collection advances nothing for (the broker
        # advances it by its trigger alone), the token the broker's reply to the commit named for it. Why: told no
        # epoch, a copy read every key of such a write from L3 by key (why "no_epoch") instead of merging it from the
        # commit's delta file, which the epoch's record names: 62,800-98,200 keys a pass after a reset rewrote every
        # state, the local burst replay of 2026-11-25. Stamped on the keys and row messages only, never counted: the
        # advance is the broker's, so the messages name no row count (bump_rows) and this registry's mark is unmoved
        epoch = bump.token
        if epoch is None and not self.advances_write_generation:
            epoch = named_commit_generation(self.table_name)
        told: AbstractContextManager[None] = nullcontext()
        if self._registry is not None and self._registry.takes_key_batches(self.table_name):
            # a copy hears the write's keys once, as Arrow at its epoch; its row messages go to every other cache and
            # the bus only (CollectionRegistry.keys_told: keys are Arrow end to end, never a Python object a key)
            told = self._registry.keys_told(self.table_name, await self._key_batch_off_loop(entity_ids), epoch)
        # the L2 deletes, written here and not in a helper of their own: this method is the write path's primitive
        # (tests/enforcement/test_epoch_discipline.py), and its L2 deletes are that path's
        with told:
            if self._nats_client is not None:
                # each key's L2 copy deleted before the broadcast names it
                limit = asyncio.Semaphore(self.INVALIDATE_CONCURRENCY)

                async def evict(entity_id: Any) -> None:
                    async with limit:
                        await self._delete_from_l2(entity_id)

                await asyncio.gather(*(evict(entity_id) for entity_id in entity_ids))
            await self._publish_rows(entity_ids, seen, generation=epoch, bump_rows=bump.rows)
        if bump.failure is not None:
            raise bump.failure

    async def _publish_rows(
        self,
        entity_ids: Sequence[Any],
        seen: Sequence[dict[str, Any] | None],
        *,
        l2_key_current: bool = False,
        generation: str | None = None,
        bump_rows: int | None = None,
    ) -> None:
        """announce a write of many rows of one advance: this process's scans of the table drop and its derived caches
        hear each row (within :meth:`CollectionRegistry.keys_told`, only those that take no key batches), and, with a
        bus, one broadcast names every row (:attr:`CacheInvalidationMessage.rows`; more than one only past
        :data:`~threetears.core.collections.invalidation_rows._BYTES_A_MESSAGE`). Why one: a broadcast a row was a
        pydantic message a row decoded on every peer's loop and turned into Arrow one at a time by a copy, ~80 ms of
        the loop per 200,000 rows (2026-11-25); one message's keys reach a copy as one Arrow batch.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared column order
        :ptype entity_ids: Sequence[Any]
        :param seen: the row each write saw, in the order of ``entity_ids`` (``None`` where none was), for the declared
            invalidation columns
        :ptype seen: Sequence[dict[str, Any] | None]
        :param l2_key_current: whether the write left this registry's scoped L2 key of every row holding the newest
            value
        :ptype l2_key_current: bool
        :param generation: the epoch the rows' commit advanced the table to, or ``None``
        :ptype generation: str | None
        :param bump_rows: how many rows that advance covers, or ``None``
        :ptype bump_rows: int | None
        :return: nothing
        :rtype: None
        """
        registry = self._registry
        if registry is None:
            if self._nats_client is None:
                self._warn_missing_nats_client_once()
            return
        registry.drop_local_scans(self.table_name)
        if registry.needs_row_messages(self.table_name):
            for entity_id, row in zip(entity_ids, seen, strict=True):
                registry.tell_derived_caches(
                    registry.row_message(
                        self.table_name,
                        entity_id,
                        l2_key_current=l2_key_current,
                        generation=generation,
                        bump_rows=bump_rows,
                        columns=self._invalidation_values(row),
                    )
                )
        if self._nats_client is None:
            self._warn_missing_nats_client_once()
            return
        columns = [self._invalidation_values(row) for row in seen] if self.invalidation_columns else None
        if len(entity_ids) < self.L1_EVICT_OFF_LOOP_KEYS:
            batches = invalidation_batches(entity_ids, columns)
        else:
            # pure: a worker thread packs a write of many rows, as _key_batch_off_loop makes its keys
            batches = await asyncio.to_thread(invalidation_batches, entity_ids, columns)
        await registry.publish_invalidations(
            self._nats_client,
            self.table_name,
            batches,
            l2_key_current=l2_key_current,
            generation=generation,
            bump_rows=bump_rows,
        )

    async def _key_batch_off_loop(self, entity_ids: Sequence[Any]) -> Any:
        """the write's keys as one Arrow batch (``delta_files.entity_key_batch``); from :attr:`L1_EVICT_OFF_LOOP_KEYS`
        keys made on a worker thread, as :meth:`_changed_rows_off_loop` makes its records: pure, so a thread may.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared order
        :ptype entity_ids: Sequence[Any]
        :return: the batch
        :rtype: pyarrow.Table
        """
        if len(entity_ids) < self.L1_EVICT_OFF_LOOP_KEYS:
            return entity_key_batch(entity_ids)
        return await asyncio.to_thread(entity_key_batch, entity_ids)

    async def adopt_stored_row(self, row: Mapping[str, Any]) -> None:
        """make every cache answer what the durable tier holds for a row written there outside this collection.

        For a writer that owns its L3 write itself -- a coordinator that materialises a file, renames it into place
        and stages it, for its own crash recovery -- and then must make the caches say what L3 now holds. Every cache
        drops its copy and the next read takes the row from L3: this process's L1 (fenced, so a read in flight does
        not cache what it read before), its absent-marker, L2, and every peer's L1 by the broadcast; a switched-on
        collection advances its write generation. L3 is not touched.

        The row is dropped, never put: a save of the same key may have committed after the caller's L3 write and
        cached a newer row, and a put of this one after it would leave the older row in L1 or L2 with nothing left to
        evict it. A committed save fences its L2 write by the revision it read before writing L3; this call comes
        after that write, so it has no such revision, and a miss is always correct.

        :param row: the row as L3 holds it, every key column included (its columns go out on the broadcast)
        :ptype row: Mapping[str, Any]
        :return: nothing
        :rtype: None
        :raises KeyError: when the row lacks a key column
        :raises ValueError: when L2 is this collection's record -- its store, or an ``l2_first`` collection whose
            reads never fall through to L3
        :raises GenerationUnavailableError: when a switched-on collection could not advance its generation; the
            caches still dropped the row and the peers were told
        """
        self._set_span_table()
        data = dict(row)
        columns = self.primary_key_columns
        missing = [column for column in columns if column not in data]
        if missing:
            raise KeyError(f"{self.table_name}.adopt_stored_row: the row lacks the key column {missing[0]!r}")
        if self.l2_is_the_store or self.reads_l2_first:
            # L2 is the record (or reads treat it as complete): dropping its key would read as the row gone, and no
            # read would fall through to the L3 row this call is about
            raise ValueError(
                f"{self.table_name}.adopt_stored_row: L2 is this collection's record (its store, or read first and "
                "never past), so a row written to L3 outside it cannot be adopted by dropping caches"
            )
        entity_id: Any = data[columns[0]] if len(columns) == 1 else tuple(data[column] for column in columns)
        bump = await self._bump_after_commit([self.changed_row(entity_id, data)])
        self._clear_l1_marker(entity_id)
        self._evict_l1(entity_id)
        await self._delete_from_l2(entity_id)
        await self._announce_row(entity_id, bump=bump, row=data)
        if bump.failure is not None:
            raise bump.failure

    async def announce_flushed(self, rows: Sequence[dict[str, Any]]) -> None:
        """say that a flush of the write buffer has committed ``rows`` of this table to L3.

        Called by :func:`~threetears.core.collections.flush.flush_pending` once per table per
        flush, after the rows have landed. A write-behind save broadcasts when it is made, before
        its row is in L3, and advances no generation then: a cache derived from the table reads
        L3, and would be told to re-read before there was anything new to read. So a switched-on
        collection (:attr:`write_generation`) advances the generation here, once for the whole
        flush, and announces each flushed row again with it. The announcement says this pod's own
        L2 entry is current, which it is -- L2 took the row when it was saved -- so peers sharing
        the scope keep it. A collection that is not switched on does nothing.

        :param rows: the rows of this table the flush landed
        :ptype rows: Sequence[dict[str, Any]]
        :return: nothing
        :rtype: None
        :raises GenerationUnavailableError: when the generation could not be advanced; every row
            was still announced
        """
        if not rows or not self._write_generation_on:
            return
        keys = [tuple(row[column] for column in self.primary_key_columns) for row in rows]
        bump = await self._bump_generation(
            [
                self.changed_row(key if len(key) > 1 else key[0], row, l2_key_current=True)
                for key, row in zip(keys, rows, strict=True)
            ]
        )
        await self._publish_rows(
            [key if len(key) > 1 else key[0] for key in keys],
            rows,
            l2_key_current=True,
            generation=bump.token,
            bump_rows=bump.rows,
        )
        if bump.failure is not None:
            raise bump.failure

    @asynccontextmanager
    async def bypassing_write(
        self, *entity_ids: Any, conn: Any = None, rows: Sequence[dict[str, Any] | None] | None = None
    ) -> AsyncIterator[BypassingWrite]:
        """run a write that bypasses :meth:`save_entity`, then settle every cache of the rows it touched.

        The one owner of the rule for a targeted UPDATE or DELETE on a table :meth:`get` serves: the
        statement leaves L1 and L2 on every replica holding the row it replaced, so every row it may
        have changed is evicted from both and the eviction broadcast.

        - **On the collection's own pool** (``conn`` is ``None``): the rows are evicted once the
          body ends, however it ended -- a statement that raised may still have reached L3, and a
          cancelled one's outcome is as unknown. The eviction is shielded, so a cancellation
          arriving meanwhile cannot stop it partway. A body that knows it changed nothing (a
          compare-and-swap that lost) calls :meth:`BypassingWrite.unchanged` and evicts nothing,
          unless it then raises.
        - **Joined to a caller's transaction** (``conn`` given): the rows are not final until that
          transaction ends, so they are enrolled in the enclosing
          :class:`~threetears.core.collections.caller_transaction.CallerTransaction` and settled
          there. A connection no ``CallerTransaction`` opened is refused before the body runs.

        Usage::

            async with self.bypassing_write((conversation_id, schedule_id)):
                # cache-bypass: targeted UPDATE; the row is evicted from every tier once it lands.
                await self.l3_pool.execute("UPDATE ...", ...)

        :param entity_ids: the rows the write may change, when known before it -- pk values
            (single-pk) or tuples of pk values in declared column order; more can be named during
            the write with :meth:`BypassingWrite.touches`
        :ptype entity_ids: Any
        :param conn: the caller's connection the write joins, or ``None`` for the collection's pool
        :ptype conn: Any
        :param rows: the row each of ``entity_ids`` was written as, in their order, for the broadcast's invalidation
            columns (a cache derived from the table evicts what each row reaches); None when none was seen
        :ptype rows: Sequence[dict[str, Any] | None] | None
        :return: the write's handle
        :rtype: AsyncIterator[BypassingWrite]
        :raises ValueError: when ``conn`` is given and its transaction was not opened by
            ``CallerTransaction``
        :raises GenerationUnavailableError: when a switched-on collection (:attr:`write_generation`)
            on its own pool evicted the rows and could not advance its write generation
        :raises ValueError: on an L2-first collection (:attr:`l2_first`), whose record is L2: a write
            straight to L3 would be overwritten by the saver from L2
        :raises DeltaFileRefusedError: on a table that opts in to delta files
            (:attr:`writes_delta_files`): the caller's own statement writes rows no file could hold
        """
        if self.writes_delta_files:
            raise DeltaFileRefusedError(
                f"{type(self).__name__}.bypassing_write: {self.table_name} opts in to delta files, and a statement of "
                f"the caller's own writes rows no delta file can hold; write it through the collection by key"
            )
        if self.writes_l2_first:
            raise ValueError(
                f"{type(self).__name__} commits L2-first: its record is L2, and a write straight to L3 is undone by "
                f"the saver making L3 match L2. Write it through save_entity or delete"
            )
        transaction = (
            None if conn is None else CallerTransaction.join(conn, writer=f"{type(self).__name__}.bypassing_write")
        )
        write = BypassingWrite(self, transaction)
        write.touches(*entity_ids, rows=rows)
        completed = False
        try:
            yield write
            completed = True
        finally:
            if transaction is None and not (completed and write.is_unchanged):
                try:
                    await asyncio.shield(self._evict_every(write.keys, write.rows))
                except GenerationUnavailableError:
                    # already logged where the advance failed, and every row was still evicted.
                    # Raised only when the body ended cleanly: one that raised keeps its own error.
                    if completed:
                        raise

    async def _evict_every(self, entity_ids: tuple[Any, ...], rows: tuple[dict[str, Any] | None, ...]) -> None:
        """evict every row in ``entity_ids`` from L1 and L2 and broadcast it, in one call
        (:meth:`invalidate_cache_many`), as a caller's transaction settles its rows: with the rows the write named, for
        a collection that declares invalidation columns and a write that named any.

        :param entity_ids: pk values (single-pk) or tuples of pk values in declared column order
        :ptype entity_ids: tuple[Any, ...]
        :param rows: the row each key's write saw, in their order (None where none was named)
        :ptype rows: tuple[dict[str, Any] | None, ...]
        :return: nothing
        :rtype: None
        """
        if self.invalidation_columns and any(row is not None for row in rows):
            await self.invalidate_cache_many(list(entity_ids), rows=list(rows))
        else:
            # the call every collection has always been given, so one that overrides it without the keyword is
            # still settled (as CallerTransaction settles)
            await self.invalidate_cache_many(entity_ids)

    def create(self, data: dict[str, Any]) -> EntityT:
        """Create new entity (not persisted until save)."""
        return self.entity_class(data, is_new=True, collection=self)
